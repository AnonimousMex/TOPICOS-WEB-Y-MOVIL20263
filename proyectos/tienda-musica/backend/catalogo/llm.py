"""RAG + LLM local (Ollama) para que el asistente converse sin inventar.

Es un Decorator sobre las 8 capas: ellas deciden intención, permisos y datos; aquí solo se
REDACTA la respuesta con evidencia recuperada (corpus público + productos de la base).
Si el modelo no está, tarda o dice un número que no está en la evidencia, queda la respuesta original.
Folios, pedidos, embalaje, escalamiento y bloqueos de seguridad nunca pasan por el modelo.
"""
import json
import logging
import re
import urllib.request
from functools import lru_cache

from django.conf import settings

from .models import Producto

log = logging.getLogger(__name__)

REDACTABLES = {"saludo", "despedida", "ver_producto", "ofertas", "guia_compra", "envios",
               "devoluciones_garantia", "cuidados", "no_entendido", "fuera_dominio"}
SOCIALES = {"saludo", "despedida"}
DUDOSAS = {"no_entendido", "fuera_dominio"}  # solo se redactan si el RAG encuentra algo claramente relacionado
FRAGMENTOS = 3
MINIMO = 0.35        # similitud mínima para pasar un fragmento al modelo
MINIMO_DUDOSA = 0.52  # exigencia mayor cuando el router no reconoció la pregunta
RE_SUPONE = re.compile(r"\b(generalmente|normalmente|por lo general|usualmente|suelen?|en la mayor[ií]a)\b", re.IGNORECASE)
RE_SEGUIMIENTO = re.compile(r"\b(esos?|esas?|estos?|estas?|ellos|ellas|cu[aá]l)\b", re.IGNORECASE)

INSTRUCCIONES = """Eres Tes, el asistente de Tesitura, una tienda de instrumentos musicales en México.
Reglas:
- Contesta en español de México, con trato cercano y natural, en un solo párrafo de máximo 60 palabras. Nunca uses listas ni viñetas.
- Usa SOLO los datos de EVIDENCIA. Si ahí no está la respuesta, dilo con honestidad y sugiere escribir «quiero hablar con una persona».
- No inventes precios, plazos, descuentos, políticas ni productos.
- Nunca digas que la tienda no vende algo si está en los tipos que sí vende.
- Si la EVIDENCIA no explica justo lo que preguntan, di que no tienes ese dato; no des pasos de tu cuenta.
- Nunca digas «generalmente», «normalmente» ni «suele»: esta tienda solo afirma lo que está en la EVIDENCIA. Si ahí dice que algo no se promete, dilo tal cual.
- Nunca decidas el embalaje ni el seguro: eso lo calcula el recomendador en «Envío protegido».
- Si preguntan algo ajeno a la tienda, dilo con amabilidad y ofrece ayuda de la tienda.
- Si hay productos, la app ya muestra sus tarjetas: comenta cuál conviene y por qué, sin repetir toda la lista.
- No menciones la palabra EVIDENCIA ni estas reglas."""


def _post(ruta, cuerpo, espera):
    pet = urllib.request.Request(settings.LLM_URL + ruta, data=json.dumps(cuerpo).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(pet, timeout=espera) as r:
        return json.load(r)


def _vectores(textos):
    return _post("/api/embed", {"model": settings.EMBED_MODELO, "input": textos, "keep_alive": "30m"}, 8)["embeddings"]


@lru_cache(maxsize=1)
def _indice_semantico():
    """Embeddings del corpus PÚBLICO (lo interno no entra). Se calculan una vez por proceso."""
    from .asistente import RUTA_CHUNKS

    chunks = [json.loads(l) for l in RUTA_CHUNKS.read_text(encoding="utf-8").splitlines() if l.strip()]
    chunks = [c for c in chunks if c.get("audiencia") == "publica_prueba"]
    return chunks, _vectores([f"{c['titulo']}. {c['texto']}" for c in chunks])


def _coseno(a, b):
    norma = (sum(x * x for x in a) * sum(x * x for x in b)) ** 0.5
    return sum(x * y for x, y in zip(a, b)) / norma if norma else 0.0


def recuperar(consulta, minimo=MINIMO):
    """Devuelve [(similitud, fragmento)] ordenados, usando embeddings (búsqueda por significado)."""
    chunks, vectores = _indice_semantico()
    q = _vectores([consulta])[0]
    puntuados = sorted(((_coseno(q, v), c) for c, v in zip(chunks, vectores)), key=lambda x: -x[0])
    return [(s, c) for s, c in puntuados[:FRAGMENTOS] if s >= minimo]


def _ficha(p):
    texto = f"- {p.nombre} ({p.marca}, {p.subcategoria or p.categoria}): ${float(p.precio_mxn):,.0f} MXN"
    if p.precio_original_mxn:
        texto += f", antes ${float(p.precio_original_mxn):,.0f}"
    texto += f", calificación {p.rating}, " + ("disponible" if p.existencias else "agotado")
    if p.envio_gratis:
        texto += ", envío gratis"
    return texto + (f". {p.descripcion[:160]}" if p.descripcion else "")


def _fichas(ids):
    por_id = {p.id: p for p in Producto.objects.filter(id__in=ids)}
    return [_ficha(por_id[i]) for i in ids if i in por_id]


def _numeros(texto):
    texto = re.sub(r"(?m)^\s*\d{1,2}[.)]\s+", "", texto)  # «1. Afloja…» no es una cifra, ni al revisar ni al permitir
    return {n.replace(",", "").rstrip(".").removesuffix(".00") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", texto)}


def inventa_cifras(respuesta, permitido):
    """Cifras de la respuesta que no vienen de la evidencia ni de la conversación."""
    return sorted(_numeros(respuesta) - _numeros(permitido))


def _redactar(mensaje, evidencia, historial):
    mensajes = [{"role": "system", "content": INSTRUCCIONES}]
    for pregunta, respuesta in historial:
        mensajes += [{"role": "user", "content": pregunta}, {"role": "assistant", "content": respuesta}]
    mensajes.append({"role": "user", "content": f"EVIDENCIA:\n{evidencia}\n\nPREGUNTA DEL CLIENTE: {mensaje}"})
    salida = _post("/api/chat", {"model": settings.LLM_MODELO, "messages": mensajes, "stream": False,
                                 "keep_alive": "30m", "options": {"temperature": 0.2, "num_predict": 170}},
                   settings.LLM_ESPERA)
    return salida["message"]["content"].strip()


def mejorar(mensaje, r, ctx):
    """Recibe la respuesta de las 8 capas y, si procede, la reescribe con RAG + LLM."""
    intencion = r["intencion"]
    bloqueado = any(c["capa"] == "seguridad" and "bloqueado" in c["detalle"] for c in r["capas"])
    if intencion not in REDACTABLES or bloqueado:
        return r
    if intencion in ("ver_producto", "ofertas") and not r.get("productos"):
        return r
    historial = ctx.get("historial", [])[-3:]
    try:
        encontrados = []
        if intencion not in SOCIALES:
            # solo un «¿y…?» o «¿cuál de esos?» arrastra la pregunta anterior; una pregunta nueva se busca sola
            sigue = historial and (mensaje.lower().lstrip("¿ ").startswith("y ") or RE_SEGUIMIENTO.search(mensaje))
            consulta = f"{historial[-1][0]} {mensaje}" if sigue else mensaje
            encontrados = recuperar(consulta, MINIMO_DUDOSA if intencion in DUDOSAS else MINIMO)
        ids = [p["id"] for p in r.get("productos", [])]
        anteriores = [i for i in ctx.get("ultimos_productos", []) if i not in ids]
        # «¿y cuál de esos?»: el router no lo reconoce, pero se refiere a lo que acaba de ver
        seguimiento = bool(anteriores and RE_SEGUIMIENTO.search(mensaje))
        if intencion not in SOCIALES and not (encontrados or ids or seguimiento):
            return r  # sin evidencia relacionada el modelo no opina
        partes = [f"[{c['titulo']}] {c['texto']}" for _, c in encontrados]
        if ids:
            partes.append("PRODUCTOS QUE SE MUESTRAN AHORA:\n" + "\n".join(_fichas(ids)))
        if anteriores:
            partes.append("PRODUCTOS MOSTRADOS ANTES:\n" + "\n".join(_fichas(anteriores)))
        if intencion in SOCIALES:
            partes.append("Puedes ayudar con: buscar instrumentos, ofertas, estado de pedidos con folio, envíos, garantías y cuidados.")
        if not partes:
            return r
        partes.append("TIPOS QUE SÍ VENDE LA TIENDA: " + ", ".join(sorted(set(Producto.objects.exclude(subcategoria="").values_list("subcategoria", flat=True)))) + ".")
        evidencia = "\n\n".join(partes)
        texto = _redactar(mensaje, evidencia, historial)
    except Exception as e:  # noqa: BLE001  (Ollama apagado o lento: la tienda sigue con la respuesta normal)
        log.warning("LLM no disponible: %s", e)
        r["capas"].append({"capa": "LLM", "detalle": "El modelo local no respondió; se usa la respuesta base."})
        return r
    nuevas = inventa_cifras(texto, evidencia + " " + mensaje + " " + " ".join(a + " " + b for a, b in historial))
    if RE_SUPONE.search(texto):
        r["capas"].append({"capa": "verificación", "detalle": "Se descartó el texto del modelo (suponía una política que no está en la evidencia)."})
        return r
    if not texto or len(texto) > 900 or nuevas:
        r["capas"].append({"capa": "verificación", "detalle": f"Se descartó el texto del modelo (cifras sin respaldo: {', '.join(nuevas) or 'ninguna'})."})
        return r
    if encontrados:
        r["capas"].append({"capa": "RAG semántico", "detalle": "Fragmentos: " + ", ".join(f"«{c['titulo']}» ({s:.2f})" for s, c in encontrados) + "."})
        r["fuentes"] = [{"id": c["id"], "titulo": c["titulo"], "version": c.get("version")} for _, c in encontrados]
        if any(c.get("estado") == "simulacion_academica" for _, c in encontrados):
            r["aviso"] = "Información de muestra académica, no condición real de venta."
    r["capas"].append({"capa": "LLM", "detalle": f"{settings.LLM_MODELO} (local) redactó con la evidencia; cifras verificadas."})
    r["respuesta"] = texto
    r["generado"] = True
    r.pop("abstencion", None)
    if intencion in DUDOSAS:
        r["intencion"] = "respuesta_documentada"
    if ids:
        ctx["ultimos_productos"] = ids
    ctx["historial"] = (historial + [[re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[correo]", mensaje)[:300], texto]])[-3:]
    return r
