from datetime import datetime, timezone
import os
import re
from typing import Optional

from bson import ObjectId
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError, WriteError

load_dotenv()

app = FastAPI(title="Wheels Alpes - API Resenas y Calificaciones")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Conexion al cluster Admonsis de Uniandes:
# MONGO_URI = "mongodb://<usuario>:<contrasena>@157.253.236.88:8087"
# MONGO_DB  = "ISIS*******"
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.environ.get("MONGO_DB", "ISIS1511_S3_G6")

client = MongoClient(MONGO_URI)
db = client[MONGO_DB]

col_resenas = db["resenas_conductor"]
col_calificaciones = db["calificaciones_pasajero"]


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


def _limpiar_texto(texto: str) -> str:
    return re.sub(r"<[^>]+>", "", str(texto)).strip()


def _parse_oid(oid_str: str) -> ObjectId:
    if not ObjectId.is_valid(oid_str):
        raise HTTPException(status_code=400, detail="Identificador de documento invalido")
    return ObjectId(oid_str)


def _parse_fecha(valor: Optional[str], fin_dia: bool = False) -> Optional[datetime]:
    if not valor:
        return None
    texto = valor.strip()
    if len(texto) == 10:
        texto = f"{texto}T23:59:59+00:00" if fin_dia else f"{texto}T00:00:00+00:00"
    elif texto.endswith("Z"):
        texto = texto[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(texto)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Formato de fecha invalido: {valor}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _serializar(doc: dict) -> dict:
    out = {}
    for k, v in doc.items():
        if k == "_id":
            out["id"] = str(v)
        elif isinstance(v, datetime):
            out[k] = v.strftime("%Y-%m-%dT%H:%M:%SZ")
        elif isinstance(v, dict):
            out[k] = _serializar(v)
        elif isinstance(v, list):
            out[k] = [_serializar(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


@app.get("/")
def inicio():
    return {"estado": "API funcionando correctamente"}


# ==============================================================================
# RF1 - Crear resena asociada al conductor
# ==============================================================================
@app.post("/resenas", status_code=201)
def crear_resena(datos: dict):
    calificacion = datos.get("calificacion")
    comentario = _limpiar_texto(datos.get("comentario", ""))
    placa = str(datos.get("placa_vehiculo", "")).upper().strip()

    if not isinstance(calificacion, int) or calificacion < 1 or calificacion > 5:
        raise HTTPException(status_code=422, detail="La calificacion debe ser un entero entre 1 y 5")
    if len(comentario) < 5 or len(comentario) > 1000:
        raise HTTPException(status_code=422, detail="El comentario debe tener entre 5 y 1000 caracteres")
    if not re.match(r"^[A-Z]{3}[0-9]{3}$", placa):
        raise HTTPException(status_code=422, detail="La placa debe cumplir el formato ABC123")

    ahora = _ahora_utc()
    doc = {
        "id_recorrido": int(datos["id_recorrido"]),
        "placa_vehiculo": placa,
        "fecha_recorrido": _parse_fecha(datos["fecha_recorrido"]),
        "conductor": {
            "documento_identidad": int(datos["conductor"]["documento_identidad"]),
            "nombre_completo": _limpiar_texto(datos["conductor"]["nombre_completo"]),
            "universidad": _limpiar_texto(datos["conductor"]["universidad"]),
            "zona_tarifaria_origen": _limpiar_texto(datos["conductor"]["zona_tarifaria_origen"]),
        },
        "pasajero": {
            "documento_identidad": int(datos["pasajero"]["documento_identidad"]),
            "nombre_completo": _limpiar_texto(datos["pasajero"]["nombre_completo"]),
            "universidad": _limpiar_texto(datos["pasajero"]["universidad"]),
        },
        "calificacion": calificacion,
        "comentario": comentario,
        "utilidad": 0,
        "estado": "publicada",
        "fecha_creacion": ahora,
        "fecha_actualizacion": ahora,
    }

    try:
        res = col_resenas.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="El pasajero ya reseno este recorrido")
    except WriteError as err:
        raise HTTPException(status_code=400, detail=f"Error de validacion en MongoDB: {err}")

    doc["_id"] = res.inserted_id
    return {"mensaje": "Resena creada correctamente", "resena": _serializar(doc)}


# ==============================================================================
# RF2 - Editar resena del pasajero (bloqueada si fue eliminada por conductor)
# ==============================================================================
@app.put("/resenas/{resena_id}")
def editar_resena(resena_id: str, datos: dict):
    oid = _parse_oid(resena_id)
    doc = col_resenas.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Resena no encontrada")

    doc_pasajero = int(datos.get("documento_pasajero", 0))
    if doc["pasajero"]["documento_identidad"] != doc_pasajero:
        raise HTTPException(status_code=403, detail="Solo el pasajero autor puede editar la resena")

    if doc.get("estado") == "eliminada":
        eliminado_por = (doc.get("eliminacion") or {}).get("eliminado_por")
        if eliminado_por == "conductor":
            raise HTTPException(
                status_code=403,
                detail="No se puede editar una resena eliminada por el conductor",
            )
        raise HTTPException(status_code=400, detail="La resena ya fue eliminada")

    calificacion = datos.get("calificacion")
    comentario = _limpiar_texto(datos.get("comentario", ""))
    if not isinstance(calificacion, int) or calificacion < 1 or calificacion > 5:
        raise HTTPException(status_code=422, detail="La calificacion debe ser un entero entre 1 y 5")
    if len(comentario) < 5 or len(comentario) > 1000:
        raise HTTPException(status_code=422, detail="El comentario debe tener entre 5 y 1000 caracteres")

    col_resenas.update_one(
        {"_id": oid},
        {"$set": {
            "calificacion": calificacion,
            "comentario": comentario,
            "fecha_actualizacion": _ahora_utc(),
        }},
    )
    actualizada = col_resenas.find_one({"_id": oid})
    return {"mensaje": "Resena actualizada correctamente", "resena": _serializar(actualizada)}


# ==============================================================================
# RF3 - Eliminar resena propia (pasajero)
# ==============================================================================
@app.delete("/resenas/{resena_id}/pasajero")
def eliminar_resena_pasajero(resena_id: str, documento_pasajero: int = Query(...)):
    oid = _parse_oid(resena_id)
    doc = col_resenas.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Resena no encontrada")
    if doc["pasajero"]["documento_identidad"] != documento_pasajero:
        raise HTTPException(status_code=403, detail="Solo el pasajero autor puede eliminar su resena")

    ahora = _ahora_utc()
    col_resenas.update_one(
        {"_id": oid},
        {"$set": {
            "estado": "eliminada",
            "fecha_actualizacion": ahora,
            "eliminacion": {
                "eliminado_por": "pasajero",
                "motivo": "Eliminada por el pasajero",
                "fecha_eliminacion": ahora,
            },
        }},
    )
    return {"mensaje": "Resena eliminada del perfil publico del conductor"}


# ==============================================================================
# RF4 - Consultar resenas publicas de un conductor (paginadas, fecha o utilidad)
# ==============================================================================
@app.get("/conductores/{documento_conductor}/resenas")
def consultar_resenas_conductor(
    documento_conductor: int,
    ordenar_por: str = Query("fecha", pattern="^(fecha|utilidad)$"),
    pagina: int = Query(1, ge=1),
    tamano_pagina: int = Query(10, ge=1, le=50),
):
    filtro = {
        "conductor.documento_identidad": documento_conductor,
        "estado": {"$in": ["publicada", "destacada"]},
    }
    campo_orden = "utilidad" if ordenar_por == "utilidad" else "fecha_creacion"
    total = col_resenas.count_documents(filtro)
    skip = (pagina - 1) * tamano_pagina

    cursor = (
        col_resenas.find(filtro)
        .sort([(campo_orden, -1), ("fecha_creacion", -1)])
        .skip(skip)
        .limit(tamano_pagina)
    )

    items = []
    for r in cursor:
        s = _serializar(r)
        items.append({
            "id": s["id"],
            "id_recorrido": s["id_recorrido"],
            "fecha_creacion": s["fecha_creacion"],
            "calificacion": s["calificacion"],
            "comentario": s["comentario"],
            "nombre_pasajero": s["pasajero"]["nombre_completo"],
            "universidad_pasajero": s["pasajero"]["universidad"],
            "utilidad": s["utilidad"],
            "estado": s["estado"],
            "respuesta_conductor": s.get("respuesta_conductor"),
        })

    total_paginas = (total + tamano_pagina - 1) // tamano_pagina if total > 0 else 0
    return {
        "documento_conductor": documento_conductor,
        "pagina": pagina,
        "tamano_pagina": tamano_pagina,
        "total": total,
        "total_paginas": total_paginas,
        "ordenar_por": ordenar_por,
        "items": items,
    }


@app.post("/resenas/{resena_id}/util")
def votar_util_resena(resena_id: str):
    oid = _parse_oid(resena_id)
    res = col_resenas.update_one(
        {"_id": oid, "estado": {"$in": ["publicada", "destacada"]}},
        {"$inc": {"utilidad": 1}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Resena activa no encontrada")
    doc = col_resenas.find_one({"_id": oid})
    return {"id": resena_id, "utilidad": doc["utilidad"]}


# ==============================================================================
# RF5 - Consultar historial de resenas propias del pasajero
# ==============================================================================
@app.get("/pasajeros/{documento_pasajero}/resenas")
def historial_resenas_pasajero(documento_pasajero: int):
    cursor = col_resenas.find(
        {"pasajero.documento_identidad": documento_pasajero}
    ).sort("fecha_creacion", -1)

    items = []
    for r in cursor:
        s = _serializar(r)
        s["tiene_respuesta"] = "respuesta_conductor" in s and s["respuesta_conductor"] is not None
        items.append(s)

    return {
        "documento_pasajero": documento_pasajero,
        "total": len(items),
        "items": items,
    }


# ==============================================================================
# RF6 - Calificar pasajero (conductor -> pasajero)
# ==============================================================================
@app.post("/calificaciones-pasajero", status_code=201)
def calificar_pasajero(datos: dict):
    calificacion = datos.get("calificacion")
    placa = str(datos.get("placa_vehiculo", "")).upper().strip()

    if not isinstance(calificacion, int) or calificacion < 1 or calificacion > 5:
        raise HTTPException(status_code=422, detail="La calificacion debe ser un entero entre 1 y 5")
    if not re.match(r"^[A-Z]{3}[0-9]{3}$", placa):
        raise HTTPException(status_code=422, detail="La placa debe cumplir el formato ABC123")

    doc = {
        "id_recorrido": int(datos["id_recorrido"]),
        "placa_vehiculo": placa,
        "fecha_recorrido": _parse_fecha(datos["fecha_recorrido"]),
        "conductor": {
            "documento_identidad": int(datos["conductor"]["documento_identidad"]),
            "nombre_completo": _limpiar_texto(datos["conductor"]["nombre_completo"]),
            "universidad": _limpiar_texto(datos["conductor"]["universidad"]),
        },
        "pasajero": {
            "documento_identidad": int(datos["pasajero"]["documento_identidad"]),
            "nombre_completo": _limpiar_texto(datos["pasajero"]["nombre_completo"]),
            "universidad": _limpiar_texto(datos["pasajero"]["universidad"]),
        },
        "calificacion": calificacion,
        "fecha_creacion": _ahora_utc(),
    }

    comentario = _limpiar_texto(datos.get("comentario", "")) if datos.get("comentario") else ""
    if comentario:
        if len(comentario) > 500:
            raise HTTPException(status_code=422, detail="El comentario no puede superar 500 caracteres")
        doc["comentario"] = comentario

    try:
        res = col_calificaciones.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Ya se califico a este pasajero en este recorrido")
    except WriteError as err:
        raise HTTPException(status_code=400, detail=f"Error de validacion en MongoDB: {err}")

    doc["_id"] = res.inserted_id
    return {"mensaje": "Calificacion registrada correctamente", "calificacion": _serializar(doc)}


@app.get("/pasajeros/{documento_pasajero}/calificaciones")
def listar_calificaciones_pasajero(documento_pasajero: int):
    docs = list(
        col_calificaciones.find({"pasajero.documento_identidad": documento_pasajero})
        .sort("fecha_creacion", -1)
    )
    items = [_serializar(d) for d in docs]
    promedio = round(sum(d["calificacion"] for d in docs) / len(docs), 2) if docs else 0.0
    return {
        "documento_pasajero": documento_pasajero,
        "calificacion_promedio": promedio,
        "total": len(items),
        "items": items,
    }


# ==============================================================================
# RF7 - Responder resena publicamente (crear o editar respuesta oficial)
# ==============================================================================
@app.put("/resenas/{resena_id}/respuesta")
def responder_resena(resena_id: str, datos: dict):
    oid = _parse_oid(resena_id)
    doc = col_resenas.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Resena no encontrada")

    doc_conductor = int(datos.get("documento_conductor", 0))
    if doc["conductor"]["documento_identidad"] != doc_conductor:
        raise HTTPException(status_code=403, detail="Solo el conductor dueno del perfil puede responder")
    if doc.get("estado") == "eliminada":
        raise HTTPException(status_code=400, detail="No se puede responder una resena eliminada")

    texto = _limpiar_texto(datos.get("texto", ""))
    if len(texto) < 2 or len(texto) > 1000:
        raise HTTPException(status_code=422, detail="La respuesta debe tener entre 2 y 1000 caracteres")

    ahora = _ahora_utc()
    existente = doc.get("respuesta_conductor")
    fecha_creacion = existente["fecha_creacion"] if existente else ahora

    col_resenas.update_one(
        {"_id": oid},
        {"$set": {
            "respuesta_conductor": {
                "texto": texto,
                "fecha_creacion": fecha_creacion,
                "fecha_actualizacion": ahora,
            },
            "fecha_actualizacion": ahora,
        }},
    )
    actualizada = col_resenas.find_one({"_id": oid})
    return {"mensaje": "Respuesta registrada correctamente", "resena": _serializar(actualizada)}


# ==============================================================================
# RF8 - Eliminar resena del perfil del conductor (con marca de tiempo)
# ==============================================================================
@app.delete("/resenas/{resena_id}/conductor")
def eliminar_resena_conductor(resena_id: str, datos: dict):
    oid = _parse_oid(resena_id)
    doc = col_resenas.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Resena no encontrada")

    doc_conductor = int(datos.get("documento_conductor", 0))
    if doc["conductor"]["documento_identidad"] != doc_conductor:
        raise HTTPException(status_code=403, detail="Solo el conductor dueno del perfil puede eliminar esta resena")

    motivo = _limpiar_texto(datos.get("motivo", "Violacion de politicas de convivencia digital"))
    ahora = _ahora_utc()

    col_resenas.update_one(
        {"_id": oid},
        {"$set": {
            "estado": "eliminada",
            "fecha_actualizacion": ahora,
            "eliminacion": {
                "eliminado_por": "conductor",
                "motivo": motivo,
                "fecha_eliminacion": ahora,
            },
        }},
    )
    return {
        "mensaje": "Resena eliminada por politicas de convivencia",
        "fecha_eliminacion": ahora.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ==============================================================================
# RF9 - Consultar historial de resenas recibidas por el conductor
# ==============================================================================
@app.get("/conductores/{documento_conductor}/historial-resenas")
def historial_resenas_conductor(
    documento_conductor: int,
    ordenar_por: str = Query("fecha", pattern="^(fecha|calificacion)$"),
    direccion: str = Query("desc", pattern="^(asc|desc)$"),
):
    campo = "calificacion" if ordenar_por == "calificacion" else "fecha_creacion"
    sentido = 1 if direccion == "asc" else -1
    cursor = col_resenas.find(
        {"conductor.documento_identidad": documento_conductor}
    ).sort([(campo, sentido), ("fecha_creacion", -1)])

    items = []
    for r in cursor:
        s = _serializar(r)
        s["respondida"] = "respuesta_conductor" in s and s["respuesta_conductor"] is not None
        items.append(s)

    return {
        "documento_conductor": documento_conductor,
        "total": len(items),
        "items": items,
    }


@app.patch("/resenas/{resena_id}/destacar")
def cambiar_estado_destacada(resena_id: str, datos: dict):
    oid = _parse_oid(resena_id)
    doc = col_resenas.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Resena no encontrada")
    if doc["conductor"]["documento_identidad"] != int(datos.get("documento_conductor", 0)):
        raise HTTPException(status_code=403, detail="Solo el conductor dueno puede destacar la resena")
    if doc.get("estado") == "eliminada":
        raise HTTPException(status_code=400, detail="No se puede destacar una resena eliminada")

    nuevo_estado = datos.get("estado")
    if nuevo_estado not in ("publicada", "destacada"):
        raise HTTPException(status_code=422, detail="El estado debe ser 'publicada' o 'destacada'")

    col_resenas.update_one(
        {"_id": oid},
        {"$set": {"estado": nuevo_estado, "fecha_actualizacion": _ahora_utc()}},
    )
    return {"id": resena_id, "estado": nuevo_estado}


# ==============================================================================
# RFC1 - Top 10 conductores por calificacion promedio
# ==============================================================================
@app.get("/consultas/rfc1/top-conductores")
def rfc1_top_conductores(
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
    zona_tarifaria: Optional[str] = None,
):
    match_stage = {"estado": {"$in": ["publicada", "destacada"]}}
    fi = _parse_fecha(fecha_inicio, fin_dia=False)
    ff = _parse_fecha(fecha_fin, fin_dia=True)
    if fi or ff:
        rango = {}
        if fi:
            rango["$gte"] = fi
        if ff:
            rango["$lte"] = ff
        match_stage["fecha_creacion"] = rango
    if zona_tarifaria:
        match_stage["conductor.zona_tarifaria_origen"] = zona_tarifaria

    pipeline = [
        {"$match": match_stage},
        {"$group": {
            "_id": "$conductor.documento_identidad",
            "nombre_conductor": {"$first": "$conductor.nombre_completo"},
            "universidad": {"$first": "$conductor.universidad"},
            "zona_tarifaria_origen": {"$first": "$conductor.zona_tarifaria_origen"},
            "calificacion_promedio": {"$avg": "$calificacion"},
            "total_resenas": {"$sum": 1},
            "recorridos_unicos": {"$addToSet": "$id_recorrido"},
        }},
        {"$project": {
            "_id": 0,
            "documento_conductor": "$_id",
            "nombre_conductor": 1,
            "universidad": 1,
            "zona_tarifaria_origen": 1,
            "calificacion_promedio": {"$round": ["$calificacion_promedio", 2]},
            "total_resenas": 1,
            "viajes_completados": {"$size": "$recorridos_unicos"},
        }},
        {"$sort": {"calificacion_promedio": -1, "total_resenas": -1, "nombre_conductor": 1}},
        {"$limit": 10},
    ]
    items = list(col_resenas.aggregate(pipeline))
    return {"total": len(items), "items": items}


# ==============================================================================
# RFC2 - Evolucion mensual de la reputacion de un conductor en un ano
# ==============================================================================
@app.get("/consultas/rfc2/evolucion-conductor/{documento_conductor}")
def rfc2_evolucion_conductor(documento_conductor: int, anio: int = Query(2026, ge=2020, le=2035)):
    inicio_anio = datetime(anio, 1, 1, tzinfo=timezone.utc)
    fin_anio = datetime(anio + 1, 1, 1, tzinfo=timezone.utc)

    pipeline = [
        {"$match": {
            "conductor.documento_identidad": documento_conductor,
            "estado": {"$in": ["publicada", "destacada"]},
            "fecha_creacion": {"$gte": inicio_anio, "$lt": fin_anio},
        }},
        {"$group": {
            "_id": {"$month": "$fecha_creacion"},
            "nombre_conductor": {"$first": "$conductor.nombre_completo"},
            "calificacion_promedio": {"$avg": "$calificacion"},
            "suma_calificaciones": {"$sum": "$calificacion"},
            "total_resenas": {"$sum": 1},
            "calificacion_min": {"$min": "$calificacion"},
            "calificacion_max": {"$max": "$calificacion"},
        }},
        {"$project": {
            "_id": 0,
            "mes": "$_id",
            "nombre_conductor": 1,
            "calificacion_promedio": {"$round": ["$calificacion_promedio", 2]},
            "suma_calificaciones": 1,
            "total_resenas": 1,
            "calificacion_min": 1,
            "calificacion_max": 1,
        }},
        {"$sort": {"mes": 1}},
    ]
    serie = list(col_resenas.aggregate(pipeline))
    total_res = sum(m["total_resenas"] for m in serie)
    suma_tot = sum(m["suma_calificaciones"] for m in serie)
    nombre = serie[0]["nombre_conductor"] if serie else ""
    for m in serie:
        m.pop("nombre_conductor", None)
        m.pop("suma_calificaciones", None)

    return {
        "documento_conductor": documento_conductor,
        "nombre_conductor": nombre,
        "anio": anio,
        "promedio_anual": round(suma_tot / total_res, 2) if total_res else 0.0,
        "total_resenas_anio": total_res,
        "serie_mensual": serie,
    }


# ==============================================================================
# RFC3 - Perfil comparativo de conductores por universidad vs promedio zonal
# ==============================================================================
@app.get("/consultas/rfc3/comparativo-universidad")
def rfc3_comparativo_universidad(universidad: str = Query("UniAndes")):
    pipeline = [
        {"$match": {"estado": {"$in": ["publicada", "destacada"]}}},
        {"$facet": {
            "promedios_zonales": [
                {"$group": {
                    "_id": "$conductor.zona_tarifaria_origen",
                    "promedio_zonal_raw": {"$avg": "$calificacion"},
                }},
            ],
            "conductores_uni": [
                {"$match": {"conductor.universidad": universidad}},
                {"$group": {
                    "_id": "$conductor.documento_identidad",
                    "nombre_conductor": {"$first": "$conductor.nombre_completo"},
                    "universidad": {"$first": "$conductor.universidad"},
                    "zona_tarifaria_origen": {"$first": "$conductor.zona_tarifaria_origen"},
                    "calificacion_promedio_raw": {"$avg": "$calificacion"},
                    "total_resenas": {"$sum": 1},
                    "resenas_respondidas": {
                        "$sum": {"$cond": [{"$ifNull": ["$respuesta_conductor", False]}, 1, 0]}
                    },
                }},
            ],
        }},
        {"$unwind": "$conductores_uni"},
        {"$addFields": {
            "zona_info": {
                "$arrayElemAt": [
                    {"$filter": {
                        "input": "$promedios_zonales",
                        "as": "z",
                        "cond": {"$eq": ["$$z._id", "$conductores_uni.zona_tarifaria_origen"]},
                    }},
                    0,
                ]
            }
        }},
        {"$project": {
            "_id": 0,
            "documento_conductor": "$conductores_uni._id",
            "nombre_conductor": "$conductores_uni.nombre_conductor",
            "universidad": "$conductores_uni.universidad",
            "zona_tarifaria_origen": "$conductores_uni.zona_tarifaria_origen",
            "calificacion_promedio": {"$round": ["$conductores_uni.calificacion_promedio_raw", 2]},
            "total_resenas": "$conductores_uni.total_resenas",
            "porcentaje_con_respuesta": {
                "$round": [
                    {"$multiply": [
                        {"$divide": ["$conductores_uni.resenas_respondidas", "$conductores_uni.total_resenas"]},
                        100,
                    ]},
                    2,
                ]
            },
            "promedio_zonal": {"$round": ["$zona_info.promedio_zonal_raw", 2]},
            "diferencia_vs_zona": {
                "$round": [
                    {"$subtract": ["$conductores_uni.calificacion_promedio_raw", "$zona_info.promedio_zonal_raw"]},
                    2,
                ]
            },
            "por_debajo_promedio_zonal": {
                "$lt": ["$conductores_uni.calificacion_promedio_raw", "$zona_info.promedio_zonal_raw"]
            },
        }},
        {"$sort": {"diferencia_vs_zona": 1, "nombre_conductor": 1}},
    ]
    items = list(col_resenas.aggregate(pipeline))
    bajo_zonal = sum(1 for x in items if x["por_debajo_promedio_zonal"])
    return {
        "universidad": universidad,
        "total_conductores": len(items),
        "total_por_debajo_promedio_zonal": bajo_zonal,
        "items": items,
    }


# ==============================================================================
# RFA1 - Tablero de reputacion del conductor
# ==============================================================================
@app.get("/analitica/rfa1/conductor/{documento_conductor}")
def rfa1_tablero_conductor(
    documento_conductor: int,
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
):
    match_stage = {"conductor.documento_identidad": documento_conductor}
    fi = _parse_fecha(fecha_inicio, fin_dia=False)
    ff = _parse_fecha(fecha_fin, fin_dia=True)
    if fi or ff:
        rango = {}
        if fi:
            rango["$gte"] = fi
        if ff:
            rango["$lte"] = ff
        match_stage["fecha_creacion"] = rango

    pipeline = [
        {"$match": match_stage},
        {"$facet": {
            "resumen": [
                {"$group": {
                    "_id": "$conductor.documento_identidad",
                    "nombre_conductor": {"$first": "$conductor.nombre_completo"},
                    "universidad": {"$first": "$conductor.universidad"},
                    "zona_tarifaria_origen": {"$first": "$conductor.zona_tarifaria_origen"},
                    "total_resenas_recibidas": {"$sum": 1},
                    "resenas_activas": {
                        "$sum": {"$cond": [{"$in": ["$estado", ["publicada", "destacada"]]}, 1, 0]}
                    },
                    "numero_resenas_eliminadas": {
                        "$sum": {"$cond": [{"$eq": ["$estado", "eliminada"]}, 1, 0]}
                    },
                    "numero_resenas_destacadas": {
                        "$sum": {"$cond": [{"$eq": ["$estado", "destacada"]}, 1, 0]}
                    },
                    "suma_activas": {
                        "$sum": {"$cond": [{"$in": ["$estado", ["publicada", "destacada"]]}, "$calificacion", 0]}
                    },
                    "respondidas_activas": {
                        "$sum": {
                            "$cond": [
                                {"$and": [
                                    {"$in": ["$estado", ["publicada", "destacada"]]},
                                    {"$ifNull": ["$respuesta_conductor", False]},
                                ]},
                                1,
                                0,
                            ]
                        }
                    },
                }},
                {"$project": {
                    "_id": 0,
                    "documento_conductor": "$_id",
                    "nombre_conductor": 1,
                    "universidad": 1,
                    "zona_tarifaria_origen": 1,
                    "total_resenas_recibidas": 1,
                    "resenas_publicadas_y_destacadas": "$resenas_activas",
                    "numero_resenas_eliminadas": 1,
                    "numero_resenas_destacadas": 1,
                    "calificacion_promedio_general": {
                        "$cond": [
                            {"$gt": ["$resenas_activas", 0]},
                            {"$round": [{"$divide": ["$suma_activas", "$resenas_activas"]}, 2]},
                            0.0,
                        ]
                    },
                    "porcentaje_respondidas": {
                        "$cond": [
                            {"$gt": ["$resenas_activas", 0]},
                            {"$round": [{"$multiply": [{"$divide": ["$respondidas_activas", "$resenas_activas"]}, 100]}, 2]},
                            0.0,
                        ]
                    },
                }},
            ],
            "evolucion_temporal": [
                {"$match": {"estado": {"$in": ["publicada", "destacada"]}}},
                {"$group": {
                    "_id": {"anio": {"$year": "$fecha_creacion"}, "mes": {"$month": "$fecha_creacion"}},
                    "calificacion_promedio": {"$avg": "$calificacion"},
                    "total_resenas": {"$sum": 1},
                }},
                {"$project": {
                    "_id": 0,
                    "anio": "$_id.anio",
                    "mes": "$_id.mes",
                    "calificacion_promedio": {"$round": ["$calificacion_promedio", 2]},
                    "total_resenas": 1,
                }},
                {"$sort": {"anio": 1, "mes": 1}},
            ],
        }},
    ]
    res = list(col_resenas.aggregate(pipeline))[0]
    indicadores = res["resumen"][0] if res["resumen"] else {
        "documento_conductor": documento_conductor,
        "calificacion_promedio_general": 0.0,
        "total_resenas_recibidas": 0,
        "resenas_publicadas_y_destacadas": 0,
        "porcentaje_respondidas": 0.0,
        "numero_resenas_eliminadas": 0,
        "numero_resenas_destacadas": 0,
    }
    return {
        "indicadores": indicadores,
        "evolucion_temporal": res["evolucion_temporal"],
    }


# ==============================================================================
# RFA2 - Tablero de reputacion del pasajero
# ==============================================================================
@app.get("/analitica/rfa2/pasajero/{documento_pasajero}")
def rfa2_tablero_pasajero(
    documento_pasajero: int,
    fecha_inicio: Optional[str] = None,
    fecha_fin: Optional[str] = None,
):
    fi = _parse_fecha(fecha_inicio, fin_dia=False)
    ff = _parse_fecha(fecha_fin, fin_dia=True)

    match_res = {"pasajero.documento_identidad": documento_pasajero}
    match_cal = {"pasajero.documento_identidad": documento_pasajero}
    if fi or ff:
        rango = {}
        if fi:
            rango["$gte"] = fi
        if ff:
            rango["$lte"] = ff
        match_res["fecha_creacion"] = rango
        match_cal["fecha_creacion"] = rango

    pipeline_res = [
        {"$match": match_res},
        {"$group": {
            "_id": "$pasajero.documento_identidad",
            "nombre_pasajero": {"$first": "$pasajero.nombre_completo"},
            "universidad": {"$first": "$pasajero.universidad"},
            "total_resenas_escritas": {"$sum": 1},
            "calificacion_promedio_otorgada": {"$avg": "$calificacion"},
            "resenas_con_respuesta": {
                "$sum": {"$cond": [{"$ifNull": ["$respuesta_conductor", False]}, 1, 0]}
            },
        }},
        {"$project": {
            "_id": 0,
            "documento_pasajero": "$_id",
            "nombre_pasajero": 1,
            "universidad": 1,
            "total_resenas_escritas": 1,
            "calificacion_promedio_otorgada": {"$round": ["$calificacion_promedio_otorgada", 2]},
            "resenas_con_respuesta": 1,
        }},
    ]
    pipeline_cal = [
        {"$match": match_cal},
        {"$group": {
            "_id": "$pasajero.documento_identidad",
            "calificacion_promedio_recibida": {"$avg": "$calificacion"},
            "total_calificaciones_recibidas": {"$sum": 1},
        }},
        {"$project": {
            "_id": 0,
            "calificacion_promedio_recibida": {"$round": ["$calificacion_promedio_recibida", 2]},
            "total_calificaciones_recibidas": 1,
        }},
    ]

    r_list = list(col_resenas.aggregate(pipeline_res))
    c_list = list(col_calificaciones.aggregate(pipeline_cal))

    r_data = r_list[0] if r_list else {
        "documento_pasajero": documento_pasajero,
        "nombre_pasajero": "",
        "universidad": "",
        "total_resenas_escritas": 0,
        "calificacion_promedio_otorgada": 0.0,
        "resenas_con_respuesta": 0,
    }
    c_data = c_list[0] if c_list else {
        "calificacion_promedio_recibida": 0.0,
        "total_calificaciones_recibidas": 0,
    }
    return {**r_data, **c_data}
