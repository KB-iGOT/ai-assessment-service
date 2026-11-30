"""
Shared test setup.

Nothing here talks to a real service. The environment is pinned before any
`assessment` module is imported, so a developer's local `.env` cannot change
what the tests see (`load_dotenv` never overrides a variable that is already
set), and `GOOGLE_APPLICATION_CREDENTIALS` is blanked so no GenAI client is
built at import time.
"""

import os
import sys
import types

os.environ.update({
    "KARMAYOGI_API_KEY": "Bearer test-key",
    "SUNBIRD_SSO_URL": "https://sso.test/",
    "SUNBIRD_SSO_REALM": "test-realm",
    "GOOGLE_APPLICATION_CREDENTIALS": "",
    "LANGFUSE_ENABLED": "false",
    "DISABLE_AUTH_VERIFICATION": "false",
    "DOCUMENT_STORAGE_TYPE": "local",
    "NORMALIZE_OPTION_INDEX_BASE": "true",
    "QUESTION_BATCH_SIZE": "25",
})

# WeasyPrint needs native Pango/GObject libraries that a CI agent or a Windows
# laptop may not have. `exporters` imports it at module level, so without this
# stub any module that imports it fails to load. Only used when the real import
# fails.
try:
    import weasyprint  # noqa: F401
except Exception:  # pragma: no cover - depends on the machine
    _wp = types.ModuleType("weasyprint")
    _wp.HTML = object
    _wp.CSS = object
    _wp_text = types.ModuleType("weasyprint.text")
    _wp_fonts = types.ModuleType("weasyprint.text.fonts")
    _wp_fonts.FontConfiguration = object
    sys.modules.update({
        "weasyprint": _wp,
        "weasyprint.text": _wp_text,
        "weasyprint.text.fonts": _wp_fonts,
    })
