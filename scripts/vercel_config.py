"""Write web/vercel.json: the web app on Vercel, /api/* forwarded to the backend, and the same security headers the
backend sets when it serves the app itself (sora/api/middleware.py; the CSP hash of the page's inline script is
computed from web/index.html, so a change to that script needs this rerun; tests/test_ops.py checks it).

    python scripts/vercel_config.py https://sora-api-clvg.onrender.com
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sora.api import middleware  # noqa: E402

API = (sys.argv[1] if len(sys.argv) > 1 else "https://sora-api-clvg.onrender.com").rstrip("/")


def config(api: str = API) -> dict:
    sec = [{"key": "Content-Security-Policy", "value": middleware.csp(ROOT / "web" / "index.html")},
           {"key": "X-Content-Type-Options", "value": "nosniff"},
           {"key": "Referrer-Policy", "value": "strict-origin-when-cross-origin"},
           {"key": "Permissions-Policy", "value": "camera=(), microphone=(), geolocation=(self)"},
           {"key": "X-Frame-Options", "value": "DENY"},
           {"key": "Cross-Origin-Opener-Policy", "value": "same-origin"},
           {"key": "Strict-Transport-Security", "value": "max-age=31536000; includeSubDomains"}]
    return {
        "$schema": "https://openapi.vercel.sh/vercel.json",
        "framework": "vite", "installCommand": "npm ci", "buildCommand": "npm run build", "outputDirectory": "dist",
        "rewrites": [{"source": "/api/:path*", "destination": f"{api}/api/:path*"},
                     {"source": "/app/:path*", "destination": "/app/index.html"},
                     {"source": "/styleguide/:path*", "destination": "/styleguide/index.html"}],
        "headers": [{"source": "/(.*)", "headers": sec + [{"key": "Cache-Control", "value": "no-cache"}]},
                    {"source": "/assets/(.*)", "headers": [{"key": "Cache-Control", "value": "public, max-age=31536000, immutable"}]}],
    }


if __name__ == "__main__":
    out = ROOT / "web" / "vercel.json"
    out.write_text(json.dumps(config(), indent=2) + "\n", encoding="utf-8")
    print("wrote", out)
