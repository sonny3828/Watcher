# Watcher — Bot Discord Porte d'entrée & Pré-analyse OSINT

Bot Discord modulaire (`discord.py` v2.4+) conçu comme sas de validation pour un serveur privé : fiches d'arrivée persistantes sans expiration, contrôle d'accès, suivi complet des invitations, pré-analyse OSINT à la demande et gestion des bannissements temporaires.

---

## Architecture du projet

```text
Watcher/
├── bot.py                 # Point d'entrée, intents, session aiohttp, SQLite, sync slash commands
├── config.py              # Chargement & validation des variables (.env)
├── database.py            # Couche SQLite asynchrone (aiosqlite, mode WAL)
├── cogs/
│   ├── invites.py         # Cache d'invitations, logs créations/suppressions, arrivées & départs
│   ├── gatekeeper.py      # Fiches d'arrivée, boutons persistants (DynamicItem), modals, notes
│   ├── osint.py           # Détails Discord, reverse image search, check pseudo aiohttp, /osint
│   └── moderation.py      # Boucle d'expiration des temp-bans, /pending, /banlist, /unban
├── utils/
│   ├── embeds.py          # Builders d'embeds compacts et lisibles
│   └── helpers.py         # Parsing de durées, vérifications admin, calcul Alt-Check
├── .env.example
├── requirements.txt
└── README.md
```

---

## Configuration sur le Discord Developer Portal

Dans les paramètres de votre application sur le [Discord Developer Portal](https://discord.com/developers/applications) :

1. **Onglet Bot → Privileged Gateway Intents :**
   - Activer **SERVER MEMBERS INTENT** (`members = True`) — **obligatoire** pour `on_member_join`, `on_member_remove` et `/pending`.
   - Les intents standards `guilds`, `invites` et `moderation` sont configurés côté code (`bot.py`) et ne nécessitent pas d'interrupteur privilégié.
   - *(Optionnel)* `MESSAGE CONTENT INTENT` n'est pas nécessaire : le bot fonctionne exclusivement via événements, boutons persistants, modals et commandes slash.

2. **Onglet OAuth2 → URL Generator :**
   - Scopes : `bot`, `applications.commands`
   - Permissions recommandées pour le bot :
     - **Gérer les rôles** (`Manage Roles`) — pour attribuer `MEMBER_ROLE_ID` *(le rôle du bot doit être placé au-dessus de `MEMBER_ROLE_ID` dans la hiérarchie du serveur)*.
     - **Expulser des membres** (`Kick Members`)
     - **Bannir des membres** (`Ban Members`)
     - **Gérer le serveur** (`Manage Guild`) — requis pour lire la liste des invitations et leur compteur.
     - **Voir les salons**, **Envoyer des messages**, **Intégrer des liens**, **Lire l'historique des messages**.

---

## Installation & Lancement

1. **Créer l'environnement virtuel et installer les dépendances** (Python 3.11+ requis) :
   ```bash
   python -m venv .venv
   # Windows (PowerShell)
   .venv\Scripts\Activate.ps1
   # Linux / macOS
   source .venv/bin/activate

   pip install -r requirements.txt
   ```

2. **Configurer le fichier `.env`** :
   ```bash
   cp .env.example .env
   ```
   Renseigner toutes les variables dans `.env` :
   - `DISCORD_TOKEN` : Token du bot Discord.
   - `GUILD_ID` : ID du serveur privé.
   - `GATEKEEPER_CHANNEL_ID` : ID du salon où arrivent les fiches de validation.
   - `LOGS_CHANNEL_ID` : ID du salon de logs (invitations, arrivées, départs, débannissements).
   - `MEMBER_ROLE_ID` : ID du rôle attribué après validation (seul rôle donnant accès au serveur).
   - `ADMIN_ROLE_ID` : *(Optionnel)* ID du rôle autorisé à utiliser les boutons et commandes admin.
   - `ADMIN_USER_IDS` : *(Optionnel)* Liste d'IDs Discord (séparés par des virgules) autorisés sans avoir besoin d'un rôle admin visible.
   - `DATABASE_PATH` : Chemin du fichier SQLite (par défaut `watcher.db`).

3. **Lancer le bot** :
   ```bash
   python bot.py
   ```

---

## Fonctionnalités & Commandes

### Boutons sur chaque fiche (`GATEKEEPER_CHANNEL_ID`)
Les fiches restent en attente indéfiniment et leurs boutons fonctionnent même après redémarrage du bot :
- **Accepter** : Attribue `MEMBER_ROLE_ID`, tente un MP neutre en anglais, verrouille les boutons d'action (OSINT reste disponible).
- **Refuser / Kick** : Ouvre un modal pour la raison, envoie un MP neutre en anglais avant le kick, kick le membre et journalise en base.
- **Bannir** : Ouvre un modal avec durée (`1h`, `24h`, `7d`, `30d`, `perm`) et raison, envoie un MP neutre en anglais avant le ban, bannit et planifie le débannissement automatique si temporaire.
- **OSINT / Enquête** : Affiche en message **éphémère** (2 embeds + bouton **Exporter `.txt`**) le profil Discord complet, corrélations internes, changements d'identité, APIs publiques, plateformes passives, reverse image search et Google Dorks.
- **Note** : Permet d'ajouter ou modifier une note privée directement sur la fiche sans valider ni refuser la demande.

### Protection & Traçabilité automatiques
- **Alerte Alt automatique dès l'arrivée :** Signale directement sur la fiche Gatekeeper si un nouvel arrivant partage le même hash d'avatar ou un pseudo très proche d'un compte refusé/banni.
- **Suivi des changements d'identité :** Enregistre et logge dans `LOGS_CHANNEL_ID` les changements d'username, nom global, pseudo serveur et avatar (avec alerte Watchlist/Blacklist si correspondance).

### Commandes Slash (réservées aux admins)
- `/pending` : Liste les membres toujours sur le serveur sans `MEMBER_ROLE_ID`, triés par niveau de risque, avec lien direct vers leur fiche.
- `/osint <user>` : Lance le rapport OSINT approfondi éphémère (avec export `.txt`) sur n'importe quel membre ou ID Discord.
- `/inviter <user>` : Audit complet d'un inviteur (comptes amenés, statuts et taux de fiabilité).
- `/watchlist add | remove | list` : Gère la Watchlist (`user_id`, `keyword`, `avatar_hash`) — alerte rouge sur la fiche d'arrivée.
- `/blacklist add | remove | list` : Gère la Blacklist (`user_id`, `keyword`, `avatar_hash`) — ban ou kick automatique immédiat à l'arrivée + MP neutre en anglais.
- `/banlist` : Affiche les bannissements temporaires actifs avec temps restant et raison.
- `/unban <user_id>` : Débannit manuellement un utilisateur et nettoie la base des temp-bans.
