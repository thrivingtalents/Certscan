"""Build the Firebase Hosting folder: copies static/ to public/static/ so Firebase's CDN serves
the CSS, scripts, fonts and logo. Every other address is passed on to the app on Cloud Run."""
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / "public"

if PUBLIC.exists():
    shutil.rmtree(PUBLIC)
shutil.copytree(ROOT / "static", PUBLIC / "static")
count = sum(1 for p in PUBLIC.rglob("*") if p.is_file())
print(f"public/ ready: {count} static files")
