"""WeasyPrint HTML-to-PDF Renderer for Lembar Pemeriksaan (Inspection Sheet)."""
from __future__ import annotations

import os

from jinja2 import Environment, FileSystemLoader, select_autoescape

from models.inspection_sheet import InspectionSheetPayload

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")

_jinja_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"], default_for_string=True, default=True),
)


def _strict_no_network_fetcher(url: str, *args, **kwargs):
    """Block all outbound network fetches from WeasyPrint to prevent SSRF."""
    if url.startswith("data:"):
        import weasyprint
        return weasyprint.default_url_fetcher(url, *args, **kwargs)
    raise ValueError(f"Blocked external/file URL fetch in inspection sheet PDF renderer: {url}")


def render_lp_html(payload: InspectionSheetPayload) -> str:
    """Render InspectionSheetPayload to escaped HTML using lembar_pemeriksaan.html."""
    template = _jinja_env.get_template("lembar_pemeriksaan.html")
    return template.render(payload=payload)


def render_lp_pdf(payload: InspectionSheetPayload) -> bytes:
    """Render InspectionSheetPayload to PDF bytes via Jinja2 + WeasyPrint."""
    import weasyprint

    html_str = render_lp_html(payload)
    return weasyprint.HTML(string=html_str, url_fetcher=_strict_no_network_fetcher).write_pdf()
