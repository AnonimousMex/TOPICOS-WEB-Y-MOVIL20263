# Microservicios de entregas con Docker

Ejecuta este comando desde la carpeta de la práctica.

```sh
docker compose up --build
```

Abre http://127.0.0.1:8080/, elige el modelo y envía el formulario. El
gateway sirve la página y reenvía la solicitud a Pedidos. Pedidos consulta
a Recomendar y devuelve el folio, el medio sugerido y el motivo.

En otra terminal, puedes comprobar los tres servicios y repetir la
solicitud con los datos de ejemplo.

```sh
docker compose ps
curl -sS -H 'Content-Type: application/json' --data-binary @paquete.json http://127.0.0.1:8080/pedidos
```

Consulta el [informe individual](../actividades/microservicios-docker/22121364_rivera.md)
para ver la comparación de los tres modelos y las evidencias del fallo
parcial al detener Recomendar.
