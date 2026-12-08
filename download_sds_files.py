import re
import time
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_SIZE = 10 * 1024 * 1024
OUTPUT_DIR = Path(__file__).resolve().parent / "sds_downloads"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


OFFICIAL_HOST_HINTS = (
    "thermofisher.com",
    "fishersci.",
    "sigma-aldrich.com",
    "sigmaaldrich.com",
    "merckmillipore.com",
    ".edu",
    ".gov",
    "chemicalbook.com",
)


def safe_filename(name):
    name = re.sub(r"[^A-Za-z0-9._ -]+", " ", name)
    return re.sub(r"\s+", " ", name).strip()[:180] + ".pdf"


def search_pdf_urls(query):
    params = urllib.parse.urlencode({"q": f'"{query}" "Safety Data Sheet" filetype:pdf', "format": "rss"})
    url = f"https://www.bing.com/search?{params}"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            response.raise_for_status()
        root = ET.fromstring(response.read())

    urls = []
    for item in root.findall(".//item"):
        link = item.findtext("link")
        if not link:
            continue
        link = link.strip()
        lowered = link.lower()
        if lowered.endswith(".pdf") or ".pdf" in lowered or "document.aspx" in lowered:
            urls.append(link)
    return urls


def is_official(url):
    lowered = url.lower()
    return any(host in lowered for host in OFFICIAL_HOST_HINTS)


def download_pdf(name):
    candidates = search_pdf_urls(name)
    candidates.sort(key=lambda u: (not is_official(u), len(u)))

    for url in candidates:
        try:
            with urllib.request.urlopen(url) as response:
                if response.status != 200:
                    continue
                content_type = response.headers.get("Content-Type", "").lower()
                data = response.read()

                if not data.startswith(b"%PDF-"):
                    continue
                if len(data) > MAX_SIZE:
                    continue

                output = OUTPUT_DIR / safe_filename(name)
                if output.exists():
                    continue
                output.write_bytes(data)
                return output.name, len(data), url
        except Exception:
            continue

    return None, 0, None


targets = [
    "2,4,6-Tri(2-pyridyl)-s-triazine", "ABTS extrapure", "Acetic acid", "Acetone AR",
    "Aluminium Chloride", "Amylase", "Amylopectin", "Ascorbic acid", "Beta Carotene",
    "Blood Agar Base (Infusion Agar)", "Blood Agar No.2", "Butanol", "Castor oil",
    "Chloroform", "DPPH", "DxH 500 series Diluent", "Eosin stain solution", "Ethanol",
    "Ferric chloride hexahydrate", "Folin and Ciocalteu phenol reagent", "Formalin",
    "Gallic acid", "Giemsa stain solution", "Glucose Powder", "HCl 32%", "Hexane",
    "Hydrogen Peroxide", "K2S2O8", "Linalool", "Lysine Iron Agar", "MacConkey Broth Purple",
    "Mannitol", "Metformin", "Methanol", "Monkey Broth Purple", "Nutrient Agar",
    "Petroleum ether", "Potassium Permanganate", "Quercetin dihydrate", "Resazurin sodium salt",
    "Sabouraud Dextrose Agar", "Sodium acetate", "Sodium acetate trihydrate AR",
    "Soyabean Casein Digest Medium", "Vanillin", "Ferric chloride", "Ferrous sulphate",
    "Sodium carbonate",
]

downloaded = []
failed = []

for target in targets:
    filename, size, source = download_pdf(target)
    if filename:
        downloaded.append((target, filename, size, source))
    else:
        failed.append(target)
    time.sleep(0.4)

print(f"Downloaded: {len(downloaded)}")
for name, filename, size, source in downloaded:
    print(f"OK | {name} | {filename} | {size} bytes | {source}")

print(f"Failed: {len(failed)}")
for name in failed:
    print(f"MISS | {name}")
