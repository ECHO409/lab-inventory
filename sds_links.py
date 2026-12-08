from urllib.parse import quote_plus


# Official or authoritative safety references. Direct PubChem pages are used for
# pure chemicals; exact SDS searches are used for named formulations and media.
_DIRECT_SDS_LINKS = {
    "2,4,6-tri(2-pyridyl)-s-triazine": "https://pubchem.ncbi.nlm.nih.gov/compound/2-4-6-Tris-2-pyridyl-s-triazine#section=Safety-and-Hazards",
    "abts extrapure": "https://pubchem.ncbi.nlm.nih.gov/compound/2-2-Azino-bis-3-ethylbenzothiazoline-6-sulfonic-acid#section=Safety-and-Hazards",
    "acetic acid": "https://pubchem.ncbi.nlm.nih.gov/compound/Acetic-Acid#section=Safety-and-Hazards",
    "acetone": "https://pubchem.ncbi.nlm.nih.gov/compound/Acetone#section=Safety-and-Hazards",
    "aluminium chloride": "https://pubchem.ncbi.nlm.nih.gov/compound/Aluminum-Chloride#section=Safety-and-Hazards",
    "ascorbic acid": "https://pubchem.ncbi.nlm.nih.gov/compound/Ascorbic-Acid#section=Safety-and-Hazards",
    "beta carotene": "https://pubchem.ncbi.nlm.nih.gov/compound/Beta-Carotene#section=Safety-and-Hazards",
    "butanol": "https://pubchem.ncbi.nlm.nih.gov/compound/1-Butanol#section=Safety-and-Hazards",
    "castor oil": "https://pubchem.ncbi.nlm.nih.gov/compound/Castor-Oil#section=Safety-and-Hazards",
    "chloroform": "https://pubchem.ncbi.nlm.nih.gov/compound/Chloroform#section=Safety-and-Hazards",
    "dpph": "https://pubchem.ncbi.nlm.nih.gov/compound/2-2-Diphenyl-1-picrylhydrazyl#section=Safety-and-Hazards",
    "eosin": "https://pubchem.ncbi.nlm.nih.gov/compound/Eosin-Y#section=Safety-and-Hazards",
    "ethanol": "https://pubchem.ncbi.nlm.nih.gov/compound/Ethanol#section=Safety-and-Hazards",
    "ferric chloride": "https://pubchem.ncbi.nlm.nih.gov/compound/Ferric-Chloride#section=Safety-and-Hazards",
    "ferrous sulphate": "https://pubchem.ncbi.nlm.nih.gov/compound/Ferrous-Sulfate#section=Safety-and-Hazards",
    "formalin": "https://pubchem.ncbi.nlm.nih.gov/compound/Formaldehyde#section=Safety-and-Hazards",
    "formaldehyde": "https://pubchem.ncbi.nlm.nih.gov/compound/Formaldehyde#section=Safety-and-Hazards",
    "gallic acid": "https://pubchem.ncbi.nlm.nih.gov/compound/Gallic-Acid#section=Safety-and-Hazards",
    "glucose": "https://pubchem.ncbi.nlm.nih.gov/compound/D-Glucose#section=Safety-and-Hazards",
    "hcl": "https://pubchem.ncbi.nlm.nih.gov/compound/Hydrochloric-Acid#section=Safety-and-Hazards",
    "hydrochloric acid": "https://pubchem.ncbi.nlm.nih.gov/compound/Hydrochloric-Acid#section=Safety-and-Hazards",
    "hydrogen peroxide": "https://pubchem.ncbi.nlm.nih.gov/compound/Hydrogen-Peroxide#section=Safety-and-Hazards",
    "hexane": "https://pubchem.ncbi.nlm.nih.gov/compound/N-Hexane#section=Safety-and-Hazards",
    "linalool": "https://pubchem.ncbi.nlm.nih.gov/compound/Linalool#section=Safety-and-Hazards",
    "mannitol": "https://pubchem.ncbi.nlm.nih.gov/compound/D-Mannitol#section=Safety-and-Hazards",
    "metformin": "https://pubchem.ncbi.nlm.nih.gov/compound/Metformin#section=Safety-and-Hazards",
    "methanol": "https://pubchem.ncbi.nlm.nih.gov/compound/Methanol#section=Safety-and-Hazards",
    "petroleum ether": "https://pubchem.ncbi.nlm.nih.gov/compound/N-Hexane#section=Safety-and-Hazards",
    "potassium permanganate": "https://pubchem.ncbi.nlm.nih.gov/compound/Potassium-Permanganate#section=Safety-and-Hazards",
    "potasium permanganate": "https://pubchem.ncbi.nlm.nih.gov/compound/Potassium-Permanganate#section=Safety-and-Hazards",
    "phenol": "https://pubchem.ncbi.nlm.nih.gov/compound/Phenol#section=Safety-and-Hazards",
    "quercetin": "https://pubchem.ncbi.nlm.nih.gov/compound/Quercetin#section=Safety-and-Hazards",
    "resazurin": "https://pubchem.ncbi.nlm.nih.gov/compound/Resazurin#section=Safety-and-Hazards",
    "sodium acetate": "https://pubchem.ncbi.nlm.nih.gov/compound/Sodium-Acetate#section=Safety-and-Hazards",
    "sodium carbonate": "https://pubchem.ncbi.nlm.nih.gov/compound/Sodium-Carbonate#section=Safety-and-Hazards",
    "vanillin": "https://pubchem.ncbi.nlm.nih.gov/compound/Vanillin#section=Safety-and-Hazards",
}


def _normalized_name(name):
    return " ".join(str(name or "").lower().replace("~", " ").replace("  ", " ").strip().split())


def find_sds_url(name):
    """Return a direct safety page or an exact SDS search for an inventory name."""
    normalized = _normalized_name(name)

    for key, url in _DIRECT_SDS_LINKS.items():
        if key in normalized:
            return url

    # Formulations, culture media, stains and custom mixtures need a brand-SDS search.
    query = f"{name} SDS PDF"
    return f"https://www.google.com/search?q={quote_plus(query)}"
