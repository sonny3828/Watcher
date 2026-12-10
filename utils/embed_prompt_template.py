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
            f"- `{{{{service_status:{svc}}}}}` (service autorisé : `{svc}`)"
            for svc in services_sorted
        )
    else:
        services_block = (
            "- *Aucun service configuré dans `ALLOWED_MONITORED_SERVICES` pour le moment.*"
        )

    return f"""# Spécification JSON — Moteur d'Embeds & Messages Discord

> **Instruction système pour l'IA :**
> Ce fichier définit le schéma JSON exact du moteur d'embeds de mon bot Discord. Base-toi sur cette spécification pour répondre à la demande que je vais t'écrire dans le chat.
> **Génère uniquement un bloc JSON valide** (prêt à être sauvegardé en `.json`) qui respecte strictement ces règles.
> **Règle d'or :** tu disposes de tout ce catalogue, mais **reste minimaliste** et n'utilise **QUE** les fonctionnalités réellement nécessaires à ma demande (ne rajoute jamais de boutons, de mode `v2`, de `poll`, de `webhook`, de `reactions` ou de `live` si je ne le demande pas ou si ce n'est pas pertinent).

---

## 1. Contexte du serveur (injecté automatiquement)

- **ID du serveur (`guild_id`) :** `{guild_id}`
- **Format des liens internes Discord (salons / messages) :**
  - Salon : `https://discord.com/channels/{guild_id}/CHANNEL_ID`
  - Message : `https://discord.com/channels/{guild_id}/CHANNEL_ID/MESSAGE_ID`
- **Services systemd monitorables (`ALLOWED_MONITORED_SERVICES`) :**
{services_block}

---

## 2. Modes de rendu & Règles d'exclusion mutuelle

La racine du JSON contient un champ `"mode"` :
- `"classic"` *(par défaut si omis)* : message Discord standard avec `content`, `embeds` (0 à 10), `poll` optionnel et `components` (jusqu'à 5 `ActionRow`).
- `"v2"` : Discord Components V2 via `LayoutView` avec une liste `"layout"`.

### Règles strictes d'exclusion mutuelle
1. En `"mode": "v2"`, les champs `content`, `embeds`, `poll` et `components` (racine) sont **INTERDITS**. Tout le texte et la mise en page passent par `layout`.
2. Un sondage natif (`"poll"`) est **INCOMPATIBLE** avec `"mode": "v2"` ET avec `"webhook"`.
3. N'invente jamais d'ID de rôle/salon si je ne te les fournis pas : mets un placeholder explicite comme `"REPLACE_WITH_ROLE_ID"` uniquement si un composant interactif l'exige, ou demande-moi si nécessaire. *(Rappel : pour qu'un JSON soit validé par `/embed send`, tous les IDs doivent être des entiers Discord valides.)*

---

## 3. Mode `"classic"` (Embeds + Sondages natifs)

### Limites Discord strictes (validées avant envoi)
- `content` : max **2000** caractères (ou `null`).
- `embeds` : **0 à 10** embeds par message.
- Par embed :
  - `title` : max **256** caractères
  - `description` : max **4096** caractères
  - `fields` : max **25** champs (`name` max **256**, `value` max **1024**, `inline`: `true`/`false`)
  - `author.name` : max **256** caractères
  - `footer.text` : max **2048** caractères
  - **Total cumulé** (`title` + `description` + `author.name` + `footer.text` + tous les `fields.name/value`) : max **6000** caractères par embed ET au total sur le message.
- `components` : max **5** `ActionRow` (1 menu déroulant occupe 1 ligne entière ; max 5 boutons par ligne ; `row` de `0` à `4`).

### Schéma complet `"classic"`
```json
{{
  "mode": "classic",
  "content": null,
  "embeds": [
    {{
      "title": "Titre de l'embed",
      "url": "https://exemple.com",
      "description": "Texte principal avec Markdown Discord.",
      "color": "#7C3AED",
      "timestamp": "now",
      "author": {{
        "name": "Nom de l'auteur",
        "url": "https://exemple.com",
        "icon_url": "https://exemple.com/avatar.png"
      }},
      "thumbnail": {{
        "url": "attachment://logo.png"
      }},
      "image": {{
        "url": "https://exemple.com/banniere.png"
      }},
      "fields": [
        {{ "name": "Champ 1", "value": "Valeur 1", "inline": true }},
        {{ "name": "Champ 2", "value": "Valeur 2", "inline": true }}
      ],
      "footer": {{
        "text": "Pied de page sobre",
        "icon_url": "https://exemple.com/icon.png"
      }}
    }}
  ]
}}
```
- `color` : code hexadécimal `"#7C3AED"` ou entier décimal (`8142573`).
- `timestamp` : `"now"` (heure actuelle UTC) ou chaîne ISO8601 (`"2026-06-01T12:00:00Z"`).
- `attachment://nom.ext` : utilisable dans `thumbnail.url`, `image.url`, `author.icon_url`, `footer.icon_url` (l'admin joint le fichier lors de `/embed send` / `preview` / `edit`).

### Sondage natif Discord (`poll`, optionnel en `"classic"`, sans `"webhook"`)
```json
{{
  "mode": "classic",
  "poll": {{
    "question": "Question du sondage (max 300 car.)",
    "duration_hours": 24,
    "multiple": false,
    "answers": [
      {{ "text": "Option A (max 55 car.)", "emoji": "✅" }},
      {{ "text": "Option B", "emoji": "❌" }}
    ]
  }}
}}
```
- `duration_hours` : entier de `1` à `768` (défaut `24`).
- `answers` : `1` à `10` réponses (`text` <= 55 car., `emoji` optionnel).

---

## 4. Mode `"v2"` (Discord Components V2 — `LayoutView`)

### Limites Discord Components V2
- Maximum **40** composants au total (y compris les enfants imbriqués).
- Total cumulé de texte dans les blocs `text` : max **4000** caractères.
- Un `container` ne peut pas contenir un autre `container`.

### Catalogue complet des blocs `"layout"`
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
          "content": "# Titre principal\n-# Sous-titre discret\nParagraphe Markdown."
        }},
        {{
          "type": "separator",
          "divider": true,
          "spacing": "small"
        }},
        {{
          "type": "section",
          "texts": [
            "### Bloc avec accessoire à droite",
            "Ligne 2 (1 à 3 textes max par section)"
          ],
          "accessory": {{
            "type": "thumbnail",
            "url": "https://exemple.com/thumb.png",
            "description": "Texte alternatif",
            "spoiler": false
          }}
        }},
        {{
          "type": "gallery",
          "items": [
            {{
              "url": "https://exemple.com/img1.png",
              "description": "Légende optionnelle",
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
              "url": "https://exemple.com"
            }}
          ]
        }}
      ]
    }}
  ]
}}
```
- `section.accessory` : soit `"type": "thumbnail"`, soit `"type": "button"` (avec n'importe quelle action bouton valide ci-dessous).
- `separator.spacing` : `"small"` ou `"large"`.
- `gallery.items` : `1` à `10` médias.
- `file.media` : doit obligatoirement commencer par `"attachment://"`.

---

## 5. Options globales de publication (`classic` et `v2`)

```json
{{
  "webhook": {{
    "name": "Nom personnalisé",
    "avatar_url": "https://exemple.com/avatar.png"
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
- `allowed_mentions.everyone` vaut `false` par défaut par sécurité.
- `silent: true` désactive la notification push.

---

## 6. Composants interactifs persistants
*(Placés dans `"components": [...]` en `classic`, ou dans `"action_row.components"` / `"section.accessory"` en `v2`)*

Tous les composants interactifs acceptent `"required_role_id": "123456789012345678"` (optionnel : restreint l'usage aux membres possédant ce rôle).

### A. Boutons (`"type": "button"`)
Propriétés communes : `style` (`"link"`, `"primary"`, `"secondary"`, `"success"`, `"danger"`), `label` (max 80), `emoji` (optionnel), `row` (`0..4`, `classic` uniquement), `required_role_id` (optionnel).

1. **Lien (`"action": "link"`, impose `"style": "link"`) :**
   ```json
   {{ "type": "button", "style": "link", "action": "link", "label": "Ouvrir", "url": "https://exemple.com" }}
   ```
2. **Toggle Rôle (`"action": "toggle_role"`) :**
   ```json
   {{ "type": "button", "style": "primary", "action": "toggle_role", "label": "Notifications", "role_id": "123456789012345678" }}
   ```
3. **Sous-embed éphémère (`"action": "ephemeral_embed"`) :**
   ```json
   {{
     "type": "button",
     "style": "secondary",
     "action": "ephemeral_embed",
     "label": "Détails",
     "payload_embed": {{ "title": "Informations", "description": "Visible uniquement par vous.", "color": "#3B82F6" }}
   }}
   ```
4. **Formulaire Modal (`"action": "modal"`) :**
   ```json
   {{
     "type": "button",
     "style": "success",
     "action": "modal",
     "label": "Postuler",
     "title": "Candidature",
     "target_channel_id": "123456789012345678",
     "modal_fields": [
       {{ "label": "Pseudo", "style": "short", "placeholder": "Votre pseudo", "required": true, "max_length": 50 }},
       {{ "label": "Motivations", "style": "paragraph", "required": true, "max_length": 1000 }}
     ]
   }}
   ```
   *(1 à 5 champs dans `modal_fields` ; `style`: `"short"` ou `"paragraph"`.)*
5. **Création de fil privé (`"action": "create_thread"`) :**
   ```json
   {{
     "type": "button",
     "style": "primary",
     "action": "create_thread",
     "label": "Ouvrir un ticket",
     "parent_channel_id": "123456789012345678",
     "thread_name": "ticket-{{{{username}}}}",
     "staff_role_ids": ["123456789012345678"],
     "close_button_label": "Fermer / Archiver le fil",
     "welcome_embed": {{ "title": "Support", "description": "Expliquez votre demande ici.", "color": "#7C3AED" }}
   }}
   ```
   *(Anti-doublon actif automatique par utilisateur et par bouton.)*

### B. Menus déroulants texte (`"type": "select"`)
1. **Sélection de rôles (`"action": "role_select"`) :**
   ```json
   {{
     "type": "select",
     "action": "role_select",
     "exclusive": true,
     "placeholder": "Choisissez votre rôle...",
     "min_values": 1,
     "max_values": 1,
     "options": [
       {{ "label": "Option 1", "value": "opt1", "description": "Courte description", "emoji": "🔹", "role_id": "123456789012345678" }}
     ]
   }}
   ```
2. **Menu FAQ / Wiki (`"action": "info_select"`) :**
   ```json
   {{
     "type": "select",
     "action": "info_select",
     "placeholder": "Consulter une rubrique...",
     "min_values": 1,
     "max_values": 1,
     "options": [
       {{
         "label": "Règlement",
         "value": "rules",
         "description": "Résumé des règles",
         "payload_embed": {{ "title": "Règlement", "description": "...", "color": "#7C3AED" }}
       }}
     ]
   }}
   ```

### C. Sélecteurs natifs Discord
Types supportés : `"user_select"`, `"channel_select"` (option `"channel_types": ["text", "voice", "forum"]`), `"role_select_native"`, `"mentionable_select"`.
Actions : `"log_selection"` (nécessite `target_channel_id` + optionnel `confirm_message`) ou `"ephemeral_ack"` (`confirm_message`, supporte `{{{{selection}}}}`).
```json
{{
  "type": "channel_select",
  "action": "log_selection",
  "target_channel_id": "123456789012345678",
  "channel_types": ["text", "forum"],
  "placeholder": "Sélectionnez un salon...",
  "min_values": 1,
  "max_values": 2,
  "confirm_message": "Sélection transmise."
}}
```

---

## 7. Variables dynamiques & Live Update (`"live"`)

À n'utiliser **que** pour des panneaux de monitoring ou compteurs actualisés automatiquement :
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
- `interval_seconds` : >= 30 (recommandé : `120`).
- Variables utilisables dans n'importe quel champ texte :
  - `{{{{service_status:NOM_SERVICE}}}}` -> `"OPERATIONAL"` ou `"OFFLINE"` (fait basculer la couleur du 1er embed ou 1er `container` V2 sur `colors.inactive` si un service est `OFFLINE`).
  - `{{{{last_sync}}}}` -> horodatage relatif Discord `<t:UNIX:R>`.
  - `{{{{member_count}}}}` -> nombre de membres du serveur.
  - `{{{{boost_count}}}}` -> nombre de boosts du serveur.
  - `{{{{vps_cpu}}}}` -> charge CPU (ex: `14%`).
  - `{{{{vps_ram}}}}` -> utilisation RAM (ex: `42%`).

---

## 8. Consignes de design (à appliquer systématiquement)

- **Style sobre, structuré et moderne** : privilégier la lisibilité, les espaces blancs et une hiérarchie visuelle claire.
- **Zéro surcharge d'emojis** : utiliser au maximum 1 emoji discret là où il apporte du sens (jamais de guirlandes d'emojis).
- **Subtilités Markdown Discord** :
  - Titres hiérarchiques en V2 / descriptions : `# Titre`, `### Sous-section`, `-# Note discrète ou métadonnée`.
  - Citations `>` pour mettre en valeur une règle, un avertissement ou une info clé.
  - Blocs de code ```` ```yaml ```` ou ```` ```diff ```` pour les statuts techniques, logs ou comparatifs.
  - Champs côte à côte en `classic` via `"inline": true` pour des fiches compactes et équilibrées.
"""
