"""Carga los casos de clientes desde un archivo privado que nunca se sube a GitHub.

Render: Environment -> Secret Files -> casos_privados.json
Local:  definir CASOS_PRIVADOS con la ruta del archivo.
"""
import json
import os


def cargar_casos() -> dict:
    ruta = os.getenv("CASOS_PRIVADOS", "/etc/secrets/casos_privados.json")
    if not os.path.exists(ruta):
        print("[CASOS] Sin archivo de casos privados: no hay clientes en preparacion cargados")
        return {}
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"[CASOS] No se pudo leer el archivo de casos privados: {type(e).__name__}")
        return {}
