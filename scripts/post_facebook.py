#!/usr/bin/env python3
"""
Publica en la pagina de Facebook de Nexo TODAS las notas nuevas que encuentra
cada vez que corre (hasta un tope por corrida, para no saturar la pagina).

- Lee news.json (lo genera scripts/fetch_news.py).
- Recorre las categorias en rotacion fija (ORDEN) y de cada una toma la nota
  mas nueva que todavia no se publico, que tenga foto y que no sea repetida de
  otra ya publicada (comparando titulos, aunque venga de otro medio).
- Repite la vuelta por las categorias hasta publicar MAX_POR_CORRIDA notas o
  hasta que no quede nada nuevo. Lo que no entra por el tope sale en la
  corrida siguiente.
- Guarda lo publicado en scripts/estado/publicadas.json para no repetir.
- Si faltan los datos de acceso a Facebook, NO publica: solo muestra lo que
  publicaria (modo prueba).

Datos de acceso (se guardan como Secrets del repositorio, nunca en el codigo):
  FB_PAGE_ID     numero de la pagina de Facebook
  FB_PAGE_TOKEN  token de acceso de la pagina
Opcional:
  SOLO_PRUEBA=1  fuerza el modo prueba aunque haya datos de acceso
"""

import json
import os
import re
import sys
import time
import unicodedata
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

RAIZ = Path(__file__).resolve().parent.parent
NEWS = RAIZ / "news.json"
ESTADO = RAIZ / "scripts" / "estado" / "publicadas.json"

# Orden de rotacion (el mismo del menu del sitio)
ORDEN = [
    "local", "politica", "internacional", "economia", "deportes",
    "espectaculos", "tecnologia", "autos", "turismo",
    "policiales_actualidad", "vida_sana",
]

EXIGIR_FOTO = True          # saltear notas sin foto
MAX_HORAS_ANTIGUEDAD = 36   # no publicar notas mas viejas que esto
UMBRAL_REPETIDA = 0.6       # parecido de titulos a partir del cual es "la misma noticia"
DIAS_HISTORIAL = 4          # cuanto tiempo se acuerda de lo publicado
MAX_POR_CORRIDA = 25        # tope de notas por corrida
PAUSA_SEGUNDOS = 20         # espera entre una publicacion y la siguiente (20 s)
GRAPH = "https://graph.facebook.com/v21.0"

STOP = set("a al ante con contra de del desde el ella ellos en entre es esta este esto la las lo los me mi muy ni no nos o para pero por que se sin su sus un una uno y ya como mas tras sobre ser fue son han ha hay le les tu".split())


def normalizar(texto):
    t = unicodedata.normalize("NFD", texto.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.findall(r"[a-z0-9]+", t)


def claves(titulo):
    return {p for p in normalizar(titulo) if p not in STOP and len(p) > 2}


def parecido(a, b):
    ka, kb = claves(a), claves(b)
    if not ka or not kb:
        return 0.0
    # coeficiente de solapamiento: tolera titulos de distinto largo
    return len(ka & kb) / min(len(ka), len(kb))


def cargar_estado():
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"siguiente": 0, "publicadas": []}


def guardar_estado(estado):
    ESTADO.parent.mkdir(parents=True, exist_ok=True)
    ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")


def fecha_nota(nota):
    try:
        return parsedate_to_datetime(nota.get("fecha", ""))
    except Exception:
        return None


def es_candidata(nota, estado, ahora):
    link = nota.get("link", "")
    titulo = nota.get("titulo", "").strip()
    if not link or not titulo:
        return False
    if EXIGIR_FOTO and not nota.get("imagen"):
        return False
    f = fecha_nota(nota)
    if f is not None and ahora - f > timedelta(hours=MAX_HORAS_ANTIGUEDAD):
        return False
    for p in estado["publicadas"]:
        if p["link"] == link or parecido(p["titulo"], titulo) >= UMBRAL_REPETIDA:
            return False
    return True


def tiene_imagen_de_vista_previa(nota):
    """Entra a la nota y busca la imagen que Facebook usaria en la vista previa
    (etiqueta og:image). Si la pagina carga y no la tiene, devuelve False.
    Si no se puede entrar (el medio bloquea o no responde), usa como respaldo
    la foto que trae news.json."""
    try:
        r = requests.get(
            nota["link"], timeout=15,
            headers={"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"},
        )
        if r.status_code == 200:
            html = r.text[:300000]
            return bool(re.search(r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]*content=["\'][^"\']+', html, re.I)
                        or re.search(r'<meta[^>]+content=["\'][^"\']+["\'][^>]*(?:property|name)=["\']og:image["\']', html, re.I))
    except Exception:
        pass
    return bool(nota.get("imagen"))


# Temas que NO se publican solos: Facebook elimina contenido que promociona o explica
# como acceder a senales/servicios no autorizados (piraterias, IPTV, etc.).
TEMAS_BLOQUEADOS = [
    "xuper", "iptv", "magis tv", "flujo tv", "pirata", "pirateria", "piratear",
    "tv gratis", "television gratis", "ver gratis", "gratis las peliculas",
    "no autorizad", "streaming ilegal", "senal ilegal", "descargar peliculas",
    "torrent", "crackead", "cuenta premium", "cuentas premium",
]


def tema_bloqueado(nota):
    texto = " ".join(normalizar((nota.get("titulo") or "") + " " + (nota.get("link") or "")))
    return any(t in texto for t in TEMAS_BLOQUEADOS)


def dominio(link):
    try:
        d = urlparse(link).netloc.lower()
        return d[4:] if d.startswith("www.") else d
    except Exception:
        return ""


def uso_dominio(publicadas, link, ultimas=30):
    """Cuantas de las ultimas publicaciones son del mismo medio que 'link'."""
    d = dominio(link)
    return sum(1 for p in publicadas[-ultimas:] if dominio(p.get("link", "")) == d)


# Tope por medio: de las ultimas VENTANA_MEDIO publicaciones, un mismo medio puede tener a lo sumo MAX_POR_MEDIO.
# Si una categoria solo tiene notas de un medio que ya llego al tope, esa categoria se saltea en esta vuelta.
VENTANA_MEDIO = 15
MAX_POR_MEDIO = 3


def medio_al_tope(publicadas, link):
    return uso_dominio(publicadas, link, VENTANA_MEDIO) >= MAX_POR_MEDIO


def elegir_varias(news, estado, ahora, maximo, extra=None):
    """Devuelve una lista de (categoria, nota, siguiente) en orden de rotacion.
    'siguiente' es la posicion de rotacion que queda despues de esa nota."""
    cats = news["categorias"]
    n = len(ORDEN)
    elegidas = []
    # copia de lo ya publicado + lo que se va eligiendo, para no repetir dentro de la misma corrida
    vistas = {"publicadas": list(estado["publicadas"]) + list(extra or [])}
    descartadas = set()
    pos = estado["siguiente"]
    sin_novedad = 0
    while len(elegidas) < maximo and sin_novedad < n:
        i = pos % n
        cat = ORDEN[i]
        pos += 1
        candidatas = [
            x for x in cats.get(cat, [])
            if x.get("link") not in descartadas and not tema_bloqueado(x) and es_candidata(x, vistas, ahora)
            and not medio_al_tope(vistas["publicadas"], x.get("link", ""))
        ]
        candidatas.sort(key=lambda x: fecha_nota(x) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        # Variedad de medios: se prefieren los medios menos usados en las ultimas publicaciones
        # (la sort es estable: dentro de cada medio queda primero la mas reciente).
        candidatas.sort(key=lambda x: uso_dominio(vistas["publicadas"], x.get("link", "")))
        nota = None
        for c in candidatas[:6]:
            if not EXIGIR_FOTO or tiene_imagen_de_vista_previa(c):
                nota = c
                break
            descartadas.add(c["link"])
            print(f"Se saltea (sin imagen de vista previa): {c['titulo'][:70]}")
        if nota is None:
            sin_novedad += 1
            continue
        sin_novedad = 0
        elegidas.append((cat, nota, pos % n))
        vistas["publicadas"].append({"titulo": nota["titulo"], "link": nota["link"]})
    return elegidas


def recientes_de_facebook(page_id, token):
    """Pregunta a Facebook que publico la pagina en los ultimos dias.
    Sirve para no repetir notas aunque el registro del repositorio no este al dia.
    Prueba varias formas de pedirlo (Facebook rechaza algunas segun los permisos).
    Devuelve una lista de {"titulo", "link"}. Si ninguna funciona, devuelve lista vacia."""
    intentos = [
        ("posts", "message,link"), ("posts", "message"),
        ("published_posts", "message,link"), ("published_posts", "message"),
        ("feed", "message,link"), ("feed", "message"),
    ]
    for edge, campos in intentos:
        out = []
        try:
            url = f"{GRAPH}/{page_id}/{edge}"
            params = {"fields": campos, "limit": 100, "access_token": token}
            ok = True
            for _ in range(3):  # hasta 300 posts
                r = requests.get(url, params=params, timeout=30)
                if r.status_code != 200:
                    # solo el motivo que informa Facebook; nunca el token
                    print(f"Aviso: {edge} ({campos}) -> {r.status_code}: {r.text[:250]}")
                    ok = False
                    break
                j = r.json()
                for p in j.get("data", []):
                    out.append({"titulo": p.get("message", "") or "", "link": p.get("link", "") or ""})
                url = j.get("paging", {}).get("next")
                params = None
                if not url:
                    break
            if ok:
                print(f"Lectura de lo publicado: OK usando {edge} ({campos}).")
                return out
        except Exception as e:
            print(f"Aviso: {edge} ({campos}) fallo: {e}")
    print("Aviso: no se pudo leer lo publicado en Facebook; se usa solo el registro del repositorio.")
    return []


def publicar(nota, page_id, token):
    r = requests.post(
        f"{GRAPH}/{page_id}/feed",
        data={"message": nota["titulo"], "link": nota["link"], "access_token": token},
        timeout=30,
    )
    if r.status_code != 200:
        # no mostramos el token; solo el error que devuelve Facebook
        raise RuntimeError(f"Facebook respondio {r.status_code}: {r.text[:300]}")
    return r.json().get("id", "")


def main():
    ahora = datetime.now(timezone.utc)
    news = json.loads(NEWS.read_text(encoding="utf-8"))
    estado = cargar_estado()
    estado["publicadas"] = [
        p for p in estado["publicadas"]
        if ahora - datetime.fromisoformat(p["cuando"]) < timedelta(days=DIAS_HISTORIAL)
    ]

    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    token = os.environ.get("FB_PAGE_TOKEN", "").strip()
    prueba = os.environ.get("SOLO_PRUEBA") == "1" or not (page_id and token)

    extra = []
    if page_id and token:
        extra = recientes_de_facebook(page_id, token)
        print(f"Publicaciones recientes leidas de Facebook: {len(extra)}")

    elegidas = elegir_varias(news, estado, ahora, MAX_POR_CORRIDA, extra)
    if not elegidas:
        print("No hay notas nuevas para publicar ahora. No se publica nada.")
        guardar_estado(estado)
        return 0

    if prueba:
        print("MODO PRUEBA: no se publica en Facebook (faltan los datos de acceso o SOLO_PRUEBA=1).")

    hechas = 0
    fallos = 0
    for k, (cat, nota, siguiente) in enumerate(elegidas):
        print(f"\n[{k + 1}/{len(elegidas)}] Categoria: {cat}\nTitulo: {nota['titulo']}\nLink: {nota['link']}")
        if not prueba:
            try:
                post_id = publicar(nota, page_id, token)
            except Exception as e:
                print(f"ERROR al publicar: {e}")
                fallos += 1
                break  # lo que falta se reintenta en la proxima corrida
            print(f"Publicada en Facebook. id={post_id}")
        # En modo prueba tambien se registra, para poder simular la rotacion.
        estado["publicadas"].append({
            "titulo": nota["titulo"], "link": nota["link"], "categoria": cat,
            "cuando": datetime.now(timezone.utc).isoformat(),
        })
        estado["siguiente"] = siguiente
        guardar_estado(estado)  # se guarda nota por nota: si algo falla despues, no se repite
        hechas += 1
        if not prueba and k < len(elegidas) - 1:
            time.sleep(PAUSA_SEGUNDOS)

    guardar_estado(estado)
    print(f"\nListo: {hechas} nota(s) {'simuladas' if prueba else 'publicadas'}.")
    # Si fallo todo, que la corrida figure en rojo para enterarse.
    return 1 if (fallos and hechas == 0) else 0


if __name__ == "__main__":
    sys.exit(main())
