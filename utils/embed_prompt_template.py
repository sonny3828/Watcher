"""Dynamic generator for the standalone embed_ai_spec.md AI specification file."""

from __future__ import annotations

from collections.abc import Iterable


def generate_ai_spec_markdown(
    *,
    guild_id: int,
    allowed_services: Iterable[str] = (),
) -> str:
    """Build the self-contained embed_ai_spec.md content with injected guild/service context."""
    services_sorted = sorted({s.strip() for s in allowed_services if s and s.strip()})
    if services_sorted:
        services_block = "\n".join(
            f"- `{{{{service_status:{svc}}}}}` (authorized service: `{svc}`)"
            for svc in services_sorted
        )
    else:
        services_block = (
            "- *No services currently configured in `ALLOWED_MONITORED_SERVICES`.*"
        )

    return f"""# JSON Specification — Discord Embed & Message Engine

> **System instruction for the AI:**
> This file defines the exact JSON schema of my Discord bot's embed engine. Use this specification to answer the request I am about to write in chat.
> **Output only a single valid JSON code block** (ready to be saved as a `.json` file) that strictly follows these rules.
> **Golden Rule:** you have access to this entire catalog, but **stay minimalist** and ONLY use the features actually needed for my request (never add buttons, `v2` mode, `poll`, `webhook`, `reactions`, or `live` unless I ask for them or they are strictly relevant).

---

## 1. Server Context (dynamically injected)

- **Server ID (`guild_id`):** `{guild_id}`
- **Internal Discord link format (channels / messages):**
  - Channel: `https://discord.com/channels/{guild_id}/CHANNEL_ID`
  - Message: `https://discord.com/channels/{guild_id}/CHANNEL_ID/MESSAGE_ID`
- **Monitorable systemd services (`ALLOWED_MONITORED_SERVICES`):**
{services_block}

---

## 2. Rendering Modes & Mutual Exclusion Rules

The JSON root contains a `"mode"` field:
- `"classic"` *(default if omitted)*: standard Discord message with `content`, `embeds` (0 to 10), optional `poll`, and `components` (up to 5 `ActionRow`s).
- `"v2"`: Discord Components V2 via `LayoutView` using a `"layout"` list.

### Strict Mutual Exclusion Rules
1. In `"mode": "v2"`, the fields `content`, `embeds`, `poll`, and root `components` are **FORBIDDEN**. All text and layout belong inside `layout`.
2. A native poll (`"poll"`) is **INCOMPATIBLE** with `"mode": "v2"` AND with `"webhook"`.
3. Never invent role or channel IDs if I did not provide them: use an explicit placeholder like `"REPLACE_WITH_ROLE_ID"` only when an interactive component requires one, or ask me if needed. *(Note: for `/embed send` validation to pass, all IDs must be valid Discord integer snowflakes.)*

---

## 3. `"classic"` Mode (Embeds + Native Polls)

### Strict Discord Limits (validated pre-send)
- `content`: max **2000** characters (or `null`).
- `embeds`: **0 to 10** embeds per message.
- Per embed:
  - `title`: max **256** characters
  - `description`: max **4096** characters
  - `fields`: max **25** fields (`name` max **256**, `value` max **1024**, `inline`: `true`/`false`)
  - `author.name`: max **256** characters
  - `footer.text`: max **2048** characters
  - **Cumulative total** (`title` + `description` + `author.name` + `footer.text` + all `fields.name/value`): max **6000** characters per embed AND across the entire message.
- `components`: max **5** `ActionRow`s (1 select menu takes 1 full row; max 5 buttons per row; `row` from `0` to `4`).

### Full `"classic"` Schema
```json
{{
  "mode": "classic",
  "content": null,
  "embeds": [
    {{
      "title": "Embed Title",
      "url": "https://example.com",
      "description": "Main body text with Discord Markdown.",
      "color": "#7C3AED",
      "timestamp": "now",
      "author": {{
        "name": "Author Name",
        "url": "https://example.com",
        "icon_url": "https://example.com/avatar.png"
      }},
      "thumbnail": {{
        "url": "attachment://logo.png"
      }},
      "image": {{
        "url": "https://example.com/banner.png"
      }},
      "fields": [
        {{ "name": "Field 1", "value": "Value 1", "inline": true }},
        {{ "name": "Field 2", "value": "Value 2", "inline": true }}
      ],
      "footer": {{
        "text": "Clean footer text",
        "icon_url": "https://example.com/icon.png"
      }}
    }}
  ]
}}
```
- `color`: hex string `"#7C3AED"` or decimal integer (`8142573`).
- `timestamp`: `"now"` (current UTC time) or ISO8601 string (`"2026-06-01T12:00:00Z"`).
- `attachment://name.ext`: supported in `thumbnail.url`, `image.url`, `author.icon_url`, `footer.icon_url` (attached during `/embed send` / `preview` / `edit`).

### Native Discord Poll (`poll`, optional in `"classic"`, incompatible with `"webhook"`)
```json
{{
  "mode": "classic",
  "poll": {{
    "question": "Poll question (max 300 chars)",
    "duration_hours": 24,
    "multiple": false,
    "answers": [
      {{ "text": "Option A (max 55 chars)", "emoji": "✅" }},
      {{ "text": "Option B", "emoji": "❌" }}
    ]
  }}
}}
```
- `duration_hours`: integer from `1` to `768` (default `24`).
- `answers`: `1` to `10` options (`text` <= 55 chars, `emoji` optional).

---

## 4. `"v2"` Mode (Discord Components V2 — `LayoutView`)

### Discord Components V2 Limits
- Maximum **40** total components (including nested children).
- Cumulative text across all `text` blocks: max **4000** characters.
- A `container` cannot be nested inside another `container`.

### Complete `"layout"` Block Catalog
```json
{{
  "mode": "v2",
  "layout": [
    {{
      "type": "container",
      "accent_color": "#7C3AED",
      "spoiler": false,
      "children": [
        {{
          "type": "text",
          "content": "# Main Title\n-# Subtle subtitle\nMarkdown paragraph."
        }},
        {{
          "type": "separator",
          "divider": true,
          "spacing": "small"
        }},
        {{
          "type": "section",
          "texts": [
            "### Section with right accessory",
            "Line 2 (1 to 3 text items max per section)"
          ],
          "accessory": {{
            "type": "thumbnail",
            "url": "https://example.com/thumb.png",
            "description": "Alt text",
            "spoiler": false
          }}
        }},
        {{
          "type": "gallery",
          "items": [
            {{
              "url": "https://example.com/img1.png",
              "description": "Optional caption",
              "spoiler": false
            }}
          ]
        }},
        {{
          "type": "file",
          "media": "attachment://document.pdf",
          "spoiler": false
        }},
        {{
          "type": "action_row",
          "components": [
            {{
              "type": "button",
              "style": "link",
              "action": "link",
              "label": "Documentation",
              "url": "https://example.com"
            }}
          ]
        }}
      ]
    }}
  ]
}}
```
- `section.accessory`: either `"type": "thumbnail"` or `"type": "button"` (with any valid button action below).
- `separator.spacing`: `"small"` or `"large"`.
- `gallery.items`: `1` to `10` media items.
- `file.media`: must start with `"attachment://"`.

---

## 5. Global Publishing Options (`classic` and `v2`)

```json
{{
  "webhook": {{
    "name": "Custom Display Name",
    "avatar_url": "https://example.com/avatar.png"
  }},
  "reactions": ["✅", "❌", "<:custom:123456789012345678>"],
  "silent": false,
  "allowed_mentions": {{
    "roles": true,
    "users": true,
    "everyone": false
  }}
}}
```
- `allowed_mentions.everyone` defaults to `false` for safety.
- `silent: true` suppresses push notifications.

---

## 6. Persistent Interactive Components
*(Placed inside `"components": [...]` in `classic`, or inside `"action_row.components"` / `"section.accessory"` in `v2`)*

All interactive components accept an optional `"required_role_id": "123456789012345678"` (restricts usage to members holding that role).

### A. Buttons (`"type": "button"`)
Common properties: `style` (`"link"`, `"primary"`, `"secondary"`, `"success"`, `"danger"`), `label` (max 80), `emoji` (optional), `row` (`0..4`, `classic` only), `required_role_id` (optional).

1. **Link (`"action": "link"`, requires `"style": "link"`):**
   ```json
   {{ "type": "button", "style": "link", "action": "link", "label": "Open", "url": "https://example.com" }}
   ```
2. **Toggle Role (`"action": "toggle_role"`):**
   ```json
   {{ "type": "button", "style": "primary", "action": "toggle_role", "label": "Notifications", "role_id": "123456789012345678" }}
   ```
3. **Ephemeral Sub-Embed (`"action": "ephemeral_embed"`):**
   ```json
   {{
     "type": "button",
     "style": "secondary",
     "action": "ephemeral_embed",
     "label": "Details",
     "payload_embed": {{ "title": "Information", "description": "Visible only to you.", "color": "#3B82F6" }}
   }}
   ```
4. **Modal Form (`"action": "modal"`):**
   ```json
   {{
     "type": "button",
     "style": "success",
     "action": "modal",
     "label": "Apply",
     "title": "Application",
     "target_channel_id": "123456789012345678",
     "modal_fields": [
       {{ "label": "Username", "style": "short", "placeholder": "Your handle", "required": true, "max_length": 50 }},
       {{ "label": "Motivation", "style": "paragraph", "required": true, "max_length": 1000 }}
     ]
   }}
   ```
   *(1 to 5 fields in `modal_fields`; `style`: `"short"` or `"paragraph"`.)*
5. **Private Thread Creation (`"action": "create_thread"`):**
   ```json
   {{
     "type": "button",
     "style": "primary",
     "action": "create_thread",
     "label": "Open Ticket",
     "parent_channel_id": "123456789012345678",
     "thread_name": "ticket-{{{{username}}}}",
     "staff_role_ids": ["123456789012345678"],
     "close_button_label": "Close / Archive Thread",
     "welcome_embed": {{ "title": "Support", "description": "Describe your request here.", "color": "#7C3AED" }}
   }}
   ```
   *(Automatic active duplicate-thread prevention per user and per button.)*

### B. Text Select Menus (`"type": "select"`)
1. **Role Selector (`"action": "role_select"`):**
   ```json
   {{
     "type": "select",
     "action": "role_select",
     "exclusive": true,
     "placeholder": "Choose your role...",
     "min_values": 1,
     "max_values": 1,
     "options": [
       {{ "label": "Option 1", "value": "opt1", "description": "Short description", "emoji": "🔹", "role_id": "123456789012345678" }}
     ]
   }}
   ```
2. **FAQ / Wiki Menu (`"action": "info_select"`):**
   ```json
   {{
     "type": "select",
     "action": "info_select",
     "placeholder": "Browse a topic...",
     "min_values": 1,
     "max_values": 1,
     "options": [
       {{
         "label": "Rules",
         "value": "rules",
         "description": "Summary of the rules",
         "payload_embed": {{ "title": "Rules", "description": "...", "color": "#7C3AED" }}
       }}
     ]
   }}
   ```

### C. Native Discord Selectors
Supported types: `"user_select"`, `"channel_select"` (optional `"channel_types": ["text", "voice", "forum"]`), `"role_select_native"`, `"mentionable_select"`.
Actions: `"log_selection"` (requires `target_channel_id` + optional `confirm_message`) or `"ephemeral_ack"` (`confirm_message`, supports `{{{{selection}}}}`).
```json
{{
  "type": "channel_select",
  "action": "log_selection",
  "target_channel_id": "123456789012345678",
  "channel_types": ["text", "forum"],
  "placeholder": "Select a channel...",
  "min_values": 1,
  "max_values": 2,
  "confirm_message": "Selection submitted."
}}
```

---

## 7. Dynamic Variables & Live Update (`"live"`)

Use **only** for monitoring dashboards or live counters that update automatically:
```json
{{
  "live": {{
    "interval_seconds": 120,
    "colors": {{
      "active": "#22C55E",
      "inactive": "#EF4444"
    }}
  }}
}}
```
- `interval_seconds`: >= 30 (recommended: `120`).
- Variables supported in any text field:
  - `{{{{service_status:SERVICE_NAME}}}}` -> `"OPERATIONAL"` or `"OFFLINE"` (automatically switches the 1st embed or 1st V2 `container` color to `colors.inactive` if any service is `OFFLINE`).
  - `{{{{last_sync}}}}` -> Discord relative timestamp `<t:UNIX:R>`.
  - `{{{{member_count}}}}` -> server member count.
  - `{{{{boost_count}}}}` -> server boost count.
  - `{{{{vps_cpu}}}}` -> CPU usage (e.g. `14%`).
  - `{{{{vps_ram}}}}` -> RAM usage (e.g. `42%`).

---

## 8. Design Guidelines (apply consistently)

- **Clean, structured, modern aesthetic**: prioritize readability, whitespace, and clear visual hierarchy.
- **No emoji clutter**: use at most 1 subtle emoji where meaningful (never emoji chains).
- **Discord Markdown craft**:
  - Hierarchical headings in V2 / descriptions: `# Title`, `### Subsection`, `-# Subtle footnote or metadata`.
  - Blockquotes `>` to highlight key rules, warnings, or callouts.
  - ```` ```yaml ```` or ```` ```diff ```` code blocks for technical statuses, logs, or comparisons.
  - Side-by-side fields in `classic` via `"inline": true` for compact, balanced layouts.
"""
