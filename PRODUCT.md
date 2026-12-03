# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Authors (primary):** academic researchers who write conversational bots as YAML projects in the Chatvoice DSL, upload or git-import them, edit project files, and review conversation logs, tags, documents and stats. Their workflow drives design decisions.
- **Participants (secondary):** people who chat with a deployed bot through the web chat (WebSocket) interface.
- Both groups use phones and desktops.
- **Admins:** manage users and records through the starlette-admin panel (`/admin`).
- Each bots have their own html landing pages and pages which have their own design

## Product Purpose

Chatvoice lets researchers build and run scripted, LLM-assisted dialogue agents without writing an app: a bot is a project folder (`main.yaml`, templates, prompts, plugins, content pages), and the platform serves it over the web, keeps per-user memory across sessions, and logs every turn for analysis. Success means an author can go from script to a running study bot, and from collected conversations to usable data.

## Positioning

A small, readable dialogue DSL (`say`, `listen`, `solve`, `llm`, `exec`, `remember`…) that mixes deterministic scripted flow with LLM calls, plus multi-project hosting where each bot can override its own templates, content and static files. Built for research control over the conversation rather than open-ended chat.

## Operating Context

- Deployed in academic settings to perform experimentation between users and bots.
- Authors iterate: edit script → run in the chat page → read conversation logs and stats → revise.
- Projects come from uploads or git repositories; plugin `.py` files from git imports wait for review.
- Per-project Jinja2 template overrides mean some participant-facing pages are customized per study.

## Capabilities and Constraints

- Server-rendered FastAPI + Jinja2, with HTMX and Alpine.js; Tailwind + DaisyUI compiled at startup.
- Pages: public/markdown content, login, project list/create/import, file editor, conversation logs and stats (histograms), chatbot page, profile.
- Current interface copy is in Spanish (observed, not confirmed as a binding requirement).
- Participant-facing chat pages should be fully per-project.

## Evidence on Hand

- Example bot: `conversations/hello_world/`. Authoring docs: `chatvoice/content/documentation.md`.
- No testimonials, study results, or usage metrics exist; do not fabricate them.

## Product Principles

1. Authors first: the script → test → review loop should be fast and legible.
2. Treat conversations as sensitive data: they may contain personal or mental-health information, so make privacy, who-can-see-what, and deletion clear.
3. Research control over flashiness: show participants a calm, trustworthy conversation; show authors exactly what happened in it.
4. Each project may own its participant-facing look; the core app must not fight per-project overrides.

## Accessibility & Inclusion

- Fully usable on phones and desktops, for both authors and participants.
- Participants may be in vulnerable situations; avoid pressure patterns and keep language plain.
