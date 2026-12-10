
Return ONLY valid JSON wrapped in <blueprint_json>...</blueprint_json> matching this exact schema:
{
  "product_name": "string",
  "tagline": "string",
  "revision_summary": "concise summary of design or changes",
  "design_system": {
    "default_theme": "dark",
    "themes": {
      "dark": {"bg": "#...", "surface": "#...", "surface2": "#...", "border": "#...", "text": "#...", "muted": "#...", "accent": "#...", "success": "#..."},
      "light": {"bg": "#...", "surface": "#...", "surface2": "#...", "border": "#...", "text": "#...", "muted": "#...", "accent": "#...", "success": "#..."}
    },
    "typography": {"ui_font": "...", "prose_font": "...", "mono_font": "..."},
    "layout_rules": ["..."]
  },
  "shell": {
    "desktop_layout": "string",
    "mobile_layout": "string",
    "nav_items": [{"id": "outline", "label": "Outline", "mvp": "MVP 1", "summary": "..."}]
  },
  "screens": [
    {
      "id": "slug",
      "name": "Screen Name",
      "mvp": "MVP 1-2",
      "story_codes": ["CODEX-01", "CODEX-02"],
      "route": "/path",
      "caption": "plain-English explanation",
      "desktop_html": "<div style='...'>high-fidelity realistic desktop UI mockup using inline CSS ONLY, NO <script>, NO event handlers, NO external URLs, NO <iframe></div>",
      "mobile_html": "<div style='...'>high-fidelity realistic 390px phone UI mockup using inline CSS ONLY, 44px touch targets, 0 horizontal overflow, NO <script>, NO external URLs</div>"
    }
  ],
  "ui_invariants": [
    {"id": "UI-01", "rule": "concrete enforceable UI invariant", "enforcer": "playwright_e2e | static_lint | css_tokens", "target": "desktop+mobile"}
  ]
}
CRITICAL RULES:
- Include 5 to 7 polished screens covering ALL MVPs (100% of Required Epics listed above must appear in screens[].story_codes!).
- Every desktop_html and mobile_html must look like a real, refined, modern product UI (inline styles only; NEVER use <script>, on*=, <iframe>, or http(s):// URLs).
- Keep each HTML fragment crisp and compact (<20 KB each) so the entire blueprint JSON is fast and clean.
