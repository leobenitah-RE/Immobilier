"""
France Immo MCP Server
=======================

Serveur MCP distant (remote MCP, transport streamable-http) exposant trois
outils construits sur des API publiques françaises en open data :

1. geocoder_adresse   -> Base Adresse Nationale (BAN / api-adresse.data.gouv.fr)
2. cadastre_parcelle  -> API Carto Cadastre (IGN / apicarto.ign.fr)
3. dvf_transactions   -> Demandes de Valeurs Foncières (comparables de transactions)

Objectif métier (Bridge-RE) : à partir d'une simple adresse, obtenir une
localisation précise, l'identification cadastrale du bien, et des
transactions comparables récentes à proximité pour alimenter une étude de
marché ou une analyse de sous-jacent.

IMPORTANT — fiabilité des sources :
- BAN (geocoder_adresse) : API officielle DINUM/IGN, très stable, gratuite,
  sans clé. Source de référence pour l'adressage en France.
- IGN APIcarto (cadastre_parcelle) : API officielle IGN (Géoplateforme),
  gratuite, sans clé. Couvre toute la France sauf régimes d'immatriculation
  spécifiques (Alsace-Moselle : livre foncier ; Mayotte).
- DVF (dvf_transactions) : la donnée source (DGFiP/Etalab) ne dispose pas
  d'API officielle de recherche géographique par rayon. Ce serveur interroge
  en priorité une API tierce communautaire (api.cquest.org) largement
  utilisée par l'écosystème open data français. Pour un usage décisionnel
  (financement, valorisation), ces comparables doivent être recoupés avec
  les données officielles (app.dvf.etalab.gouv.fr ou immo.data.gouv.fr) —
  ce serveur fournit systématiquement les liens correspondants.
  DVF ne couvre PAS l'Alsace-Moselle (67/68/57) ni Mayotte (976).

Déploiement : voir README.md.
"""

from __future__ import annotations

import logging
from statistics import median
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("france-immo-mcp")

BAN_SEARCH_URL = "https://api-adresse.data.gouv.fr/search/"
IGN_CADASTRE_PARCELLE_URL = "https://apicarto.ign.fr/api/cadastre/parcelle"
DVF_CQUEST_URL = "https://api.cquest.org/dvf"

DEPARTEMENTS_HORS_DVF = {"67", "68", "57", "976"}  # Alsace-Moselle + Mayotte

HTTP_TIMEOUT = 15.0
USER_AGENT = "bridge-re-france-immo-mcp/1.0 (contact: leo.benitah@bridge-re.com)"

mcp = FastMCP(
    name="france-immo",
    instructions=(
        "Outils de localisation et d'analyse immobilière France : géocodage "
        "d'adresse (BAN), identification cadastrale (IGN) et comparables de "
        "transactions (DVF). Toujours commencer par geocoder_adresse pour "
        "obtenir des coordonnées fiables avant d'appeler les deux autres outils."
    ),
)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers={"User-Agent": USER_AGENT})


def _departement_from_code_insee(code_insee: str | None, code_postal: str | None) -> str | None:
    if code_insee and len(code_insee) >= 2:
        if code_insee.startswith("97") and len(code_insee) >= 3:
            return code_insee[:3]
        return code_insee[:2]
    if code_postal and len(code_postal) >= 2:
        return code_postal[:2]
    return None


def _to_json_param(obj: Any) -> str:
    import json

    return json.dumps(obj)


@mcp.tool()
async def geocoder_adresse(adresse: str, limite: int = 5) -> dict[str, Any]:
    """Géocode une adresse française via la Base Adresse Nationale (BAN).

    Renvoie les meilleures correspondances avec coordonnées précises
    (WGS84), code INSEE de la commune, code postal et un score de confiance.
    Toujours utiliser ce résultat comme point de départ avant d'appeler
    cadastre_parcelle ou dvf_transactions.

    Args:
        adresse: Adresse en texte libre (ex: "12 rue de Rivoli 75004 Paris").
        limite: Nombre maximum de résultats à retourner (1 à 20).
    """
    limite = max(1, min(limite, 20))
    async with _client() as client:
        try:
            resp = await client.get(
                BAN_SEARCH_URL, params={"q": adresse, "limit": limite}
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("BAN search failed: %s", exc)
            return {
                "success": False,
                "error": f"Échec de l'appel à la Base Adresse Nationale : {exc}",
                "resultats": [],
            }

        data = resp.json()
        resultats = []
        for feature in data.get("features", []):
            props = feature.get("properties", {})
            coords = feature.get("geometry", {}).get("coordinates", [None, None])
            lon, lat = coords[0], coords[1]
            code_insee = props.get("citycode")
            code_postal = props.get("postcode")
            resultats.append(
                {
                    "label": props.get("label"),
                    "score": props.get("score"),
                    "type": props.get("type"),  # housenumber, street, locality, municipality
                    "numero": props.get("housenumber"),
                    "rue": props.get("street") or props.get("name"),
                    "code_postal": code_postal,
                    "commune": props.get("city"),
                    "code_insee": code_insee,
                    "departement": _departement_from_code_insee(code_insee, code_postal),
                    "longitude": lon,
                    "latitude": lat,
                    "contexte": props.get("context"),
                }
            )

        return {
            "success": True,
            "requete": adresse,
            "nb_resultats": len(resultats),
            "resultats": resultats,
            "avertissement": (
                None
                if resultats and (resultats[0].get("score") or 0) >= 0.6
                else "Score de confiance faible : vérifier l'adresse manuellement."
            ),
        }


@mcp.tool()
async def cadastre_parcelle(longitude: float, latitude: float) -> dict[str, Any]:
    """Identifie la ou les parcelles cadastrales contenant un point géographique.

    Utilise l'API Carto Cadastre de l'IGN (Géoplateforme). Fournir des
    coordonnées WGS84 (issues idéalement de geocoder_adresse).

    Args:
        longitude: Longitude WGS84 (ex: 2.3522).
        latitude: Latitude WGS84 (ex: 48.8566).
    """
    geom = {"type": "Point", "coordinates": [longitude, latitude]}
    async with _client() as client:
        try:
            resp = await client.get(
                IGN_CADASTRE_PARCELLE_URL,
                params={"geom": _to_json_param(geom), "_limit": 5},
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("IGN cadastre failed: %s", exc)
            return {
                "success": False,
                "error": f"Échec de l'appel à l'API Carto Cadastre (IGN) : {exc}",
                "lien_verification_manuelle": (
                    f"https://www.geoportail.gouv.fr/carte?c={longitude},{latitude}&z=19"
                ),
                "parcelles": [],
            }

        data = resp.json()
        parcelles = []
        for feature in data.get("features", []):
            props = feature.get("properties", {})
            parcelles.append(
                {
                    "code_departement": props.get("code_dep"),
                    "code_commune": props.get("code_com") or props.get("code_insee"),
                    "commune": props.get("nom_com"),
                    "prefixe": props.get("prefixe"),
                    "section": props.get("section"),
                    "numero": props.get("numero"),
                    "feuille": props.get("feuille"),
                    "contenance_m2": props.get("contenance"),
                    "identifiant_parcelle": props.get("id"),
                }
            )

        return {
            "success": True,
            "point": {"longitude": longitude, "latitude": latitude},
            "nb_parcelles": len(parcelles),
            "parcelles": parcelles,
            "lien_geoportail": f"https://www.geoportail.gouv.fr/carte?c={longitude},{latitude}&z=19",
        }


@mcp.tool()
async def dvf_transactions(
    longitude: float,
    latitude: float,
    rayon_metres: int = 500,
    annee_min: Optional[int] = None,
    type_local: Optional[str] = None,
) -> dict[str, Any]:
    """Recherche des transactions immobilières comparables (DVF) autour d'un point.

    Interroge une API géographique communautaire construite sur les données
    DVF (DGFiP/Etalab). À utiliser pour une première estimation de marché ;
    recouper systématiquement avec les liens officiels fournis dans la
    réponse avant toute décision de financement ou de valorisation.
    Non disponible en Alsace-Moselle (67/68/57) ni à Mayotte (976).

    Args:
        longitude: Longitude WGS84 du bien analysé.
        latitude: Latitude WGS84 du bien analysé.
        rayon_metres: Rayon de recherche en mètres (100 à 2000).
        annee_min: Ne garder que les mutations à partir de cette année (ex: 2021).
        type_local: Filtrer par type ("Maison", "Appartement", "Dépendance", "Local industriel...").
    """
    rayon_metres = max(50, min(rayon_metres, 2000))
    lien_officiel_dvf = "https://app.dvf.etalab.gouv.fr/"
    lien_officiel_immo = "https://immo.data.gouv.fr/"

    async with _client() as client:
        try:
            resp = await client.get(
                DVF_CQUEST_URL,
                params={"lat": latitude, "lon": longitude, "dist": rayon_metres},
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("DVF (cquest) failed: %s", exc)
            return {
                "success": False,
                "error": (
                    "Échec de l'appel à l'API DVF communautaire (api.cquest.org). "
                    f"Détail : {exc}. Cette source n'est pas garantie par un SLA officiel."
                ),
                "liens_verification_manuelle": [lien_officiel_dvf, lien_officiel_immo],
                "transactions": [],
            }

        data = resp.json()
        raw_features = data.get("features", data if isinstance(data, list) else [])

        transactions = []
        for feature in raw_features:
            props = feature.get("properties", feature) if isinstance(feature, dict) else {}
            date_mutation = props.get("date_mutation")
            annee = None
            if date_mutation:
                try:
                    annee = int(str(date_mutation)[:4])
                except ValueError:
                    annee = None

            if annee_min and annee and annee < annee_min:
                continue

            local = props.get("type_local")
            if type_local and local and type_local.lower() not in str(local).lower():
                continue

            valeur = props.get("valeur_fonciere")
            surface = props.get("surface_relle_bati") or props.get("surface_reelle_bati")
            prix_m2 = None
            try:
                if valeur and surface and float(surface) > 0:
                    prix_m2 = round(float(valeur) / float(surface), 0)
            except (TypeError, ValueError):
                prix_m2 = None

            transactions.append(
                {
                    "date_mutation": date_mutation,
                    "annee": annee,
                    "nature_mutation": props.get("nature_mutation"),
                    "type_local": local,
                    "adresse": " ".join(
                        str(part) for part in [
                            props.get("adresse_numero"),
                            props.get("adresse_nom_voie"),
                        ] if part
                    ).strip() or props.get("adresse_nom_voie"),
                    "code_postal": props.get("code_postal"),
                    "commune": props.get("nom_commune"),
                    "surface_reelle_bati_m2": surface,
                    "nb_pieces": props.get("nombre_pieces_principales"),
                    "valeur_fonciere_eur": valeur,
                    "prix_m2_eur": prix_m2,
                }
            )

        prix_m2_valides = [t["prix_m2_eur"] for t in transactions if t["prix_m2_eur"]]
        synthese = {
            "nb_transactions": len(transactions),
            "prix_m2_median_eur": round(median(prix_m2_valides)) if prix_m2_valides else None,
            "prix_m2_min_eur": round(min(prix_m2_valides)) if prix_m2_valides else None,
            "prix_m2_max_eur": round(max(prix_m2_valides)) if prix_m2_valides else None,
        }

        departement = _departement_from_code_insee(None, transactions[0]["code_postal"]) if transactions else None

        return {
            "success": True,
            "point": {"longitude": longitude, "latitude": latitude},
            "rayon_metres": rayon_metres,
            "source": "api.cquest.org (communautaire, basé sur DVF DGFiP/Etalab)",
            "avertissement": (
                "Zone potentiellement hors couverture DVF (Alsace-Moselle / Mayotte)."
                if departement in DEPARTEMENTS_HORS_DVF
                else None
            ),
            "synthese": synthese,
            "transactions": transactions,
            "liens_verification_manuelle": [lien_officiel_dvf, lien_officiel_immo],
        }


if __name__ == "__main__":
    # Transport streamable-http : nécessaire pour un remote MCP server
    # accessible depuis l'infrastructure cloud d'Anthropic (Cowork / claude.ai).
    # Le port est lu depuis la variable d'environnement PORT (convention Render/Railway/Fly.io).
    import os

    mcp.settings.host = "0.0.0.0"
    mcp.settings.port = int(os.environ.get("PORT", "8000"))
    mcp.run(transport="streamable-http")
