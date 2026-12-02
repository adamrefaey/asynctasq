"""Render the CI status and coverage badges."""

from base64 import b64encode
from pathlib import Path
import re
import sys
from xml.sax.saxutils import escape

_STATUS = {
    "success": ("passing", "#4c1"),
    "failure": ("failing", "#e05d44"),
    "cancelled": ("cancelled", "#9f9f9f"),
}
_ICONS = Path(__file__).resolve().parent.parent / "icons"


def render_badge(label: str, value: str, color: str, icon: str) -> str:
    label_width = 31 + len(label) * 6
    width = label_width + 12 + len(value) * 6
    icon_data = b64encode((_ICONS / icon).read_bytes()).decode("ascii")
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="20"
     role="img" aria-label="{escape(label)} {escape(value)}">
  <title>{escape(label)} {escape(value)}</title>
  <clipPath id="r"><rect width="{width}" height="20" rx="3"/></clipPath>
  <g clip-path="url(#r)">
    <rect width="{width}" height="20" fill="#555"/>
    <rect x="{label_width}" width="{width - label_width}" height="20" fill="{color}"/>
  </g>
  <image x="5" y="3" width="14" height="14" href="data:image/svg+xml;base64,{icon_data}"/>
  <g fill="#fff" font-family="Verdana,sans-serif" font-size="11">
    <text x="24" y="14">{escape(label)}</text>
    <text x="{label_width + 6}" y="14">{escape(value)}</text>
  </g>
</svg>
"""


def main(conclusion: str, coverage: str, directory: Path) -> None:
    status, status_color = _STATUS.get(conclusion, ("unknown", "#9f9f9f"))
    coverage_color = "#9f9f9f"
    if re.fullmatch(r"(?:100|[0-9]{1,2})%", coverage):
        percentage = int(coverage[:-1])
        coverage_color = next(
            color
            for threshold, color in [(90, "#4c1"), (75, "#dfb317"), (50, "#fe7d37"), (0, "#e05d44")]
            if percentage >= threshold
        )
    else:
        coverage = "unknown"

    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tests.svg").write_text(
        render_badge("Tests", status, status_color, "pytest.svg"), encoding="utf-8"
    )
    (directory / "coverage.svg").write_text(
        render_badge("Coverage", coverage, coverage_color, "codecov.svg"), encoding="utf-8"
    )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
