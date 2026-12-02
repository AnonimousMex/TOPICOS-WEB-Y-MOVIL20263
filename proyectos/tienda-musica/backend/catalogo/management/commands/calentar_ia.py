"""Carga en memoria el modelo de lenguaje y el de embeddings antes de una demostración.

Uso: python manage.py calentar_ia
"""
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from catalogo import llm


class Command(BaseCommand):
    help = "Precarga el LLM local y comprueba que responde."

    def handle(self, *args, **opciones):
        inicio = time.perf_counter()
        try:
            llm.recuperar("hola")
            llm._post("/api/generate", {"model": settings.LLM_MODELO, "prompt": "Di hola.", "stream": False,
                                        "keep_alive": "60m", "options": {"num_predict": 5}}, 180)
        except Exception as e:  # noqa: BLE001
            raise CommandError(f"Ollama no responde en {settings.LLM_URL} ({e}). Arráncalo con: ollama serve")
        self.stdout.write(f"IA lista: {settings.LLM_MODELO} + {settings.EMBED_MODELO} ({time.perf_counter() - inicio:.1f} s)")
