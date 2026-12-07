import time
from pathlib import Path

import markdown
import nh3
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

# Project content/*.md is user-authored (editor role, per-project) and rendered
# with `| safe` on public/authenticated pages, so the converted HTML must be
# sanitized rather than trusted. Extend nh3's default allowlist with id/class
# on a few tags so footnote anchors (footnotes extension) and code-block
# language hints (fenced_code extension) keep working.
_ALLOWED_ATTRIBUTES = {tag: set(attrs) for tag, attrs in nh3.ALLOWED_ATTRIBUTES.items()}
for _tag in ("a", "sup", "div", "code", "pre", "i", "h1", "h2", "h3", "h4", "h5", "h6"):
    _ALLOWED_ATTRIBUTES.setdefault(_tag, set())
    _ALLOWED_ATTRIBUTES[_tag] |= {"id", "class"}

# `<a data-url-for="route_name" data-url-for-params='{"key": "value"}'>` lets content
# authors link to app routes by name without running Jinja/url_for over their (untrusted)
# markdown text: base.html resolves these client-side. See base.html's chatvoiceUrlFor.
_ALLOWED_ATTRIBUTES["a"] |= {"data-url-for", "data-url-for-params"}


def render_markdown(content_text: str) -> tuple[markdown.Markdown, str]:
    """Convert markdown text to sanitized HTML. Returns (md, safe_html)."""
    # toc + attr_list give headings stable ids (`## Título { #id }`) to link to.
    md = markdown.Markdown(
        extensions=["meta", "tables", "fenced_code", "footnotes", "attr_list", "toc"]
    )
    content_html = md.convert(content_text)
    content_html = nh3.clean(content_html, attributes=_ALLOWED_ATTRIBUTES)
    return md, content_html


def markdown_page(
    view_name: str,
    content_dir: Path,  # We now pass the single aggregate object
) -> tuple[markdown.Markdown, str]:
    safe_filename = f"{Path(view_name).stem}.md"
    file_path = (content_dir / safe_filename).resolve()

    if not file_path.is_relative_to(content_dir.resolve()):
        raise HTTPException(status_code=400, detail="Invalid page name")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Page not found")

    try:
        content_text = file_path.read_text(encoding="utf-8")
    except Exception:
        raise HTTPException(status_code=500, detail="Error reading page content")

    return render_markdown(content_text)


def render_markdown_page(
    view_name: str,
    template_file: Path,
    request: Request,
    templates_front: Jinja2Templates,
    content_dir: Path,
    context: dict = {},
    is_main: bool = False,
) -> HTMLResponse:
    start_time = time.time()

    md, content_html = markdown_page(view_name, content_dir)

    context_ = {
        "content": content_html,
        "metadata": md.Meta,
        "toc": md.toc_tokens if md.Meta.get("toc") else [],
        "scope": "public",
        "active_page": "main" if is_main else md.Meta.get("active_page", [None])[0],
        "active_menu": None if is_main else md.Meta.get("active_menu", [None])[0],
        "elapsed_time_seconds": f"{time.time() - start_time:2.3f}",
    }
    context_.update(context)

    return templates_front.TemplateResponse(
        request=request,
        name=template_file,
        context=context_,
    )
