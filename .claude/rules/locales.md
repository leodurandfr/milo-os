---
paths:
  - "frontend/src/locales/**"
  - "frontend/src/services/i18n.js"
  - "frontend/tests/i18n/**"
---

# User-facing text in 8 languages

**English here is American English, from now on.** `locales/english.json` is the unmarked `en`, which in CLDR — the table every i18n library resolves against — *is* en-US, with `en-GB` as the child locale that overrides it; a British interface, if it is ever wanted, is a second locale file, never a flip of the canonical one. The file is already uniformly American, and the vocabulary it sits in is American by construction — CSS `color`, Subsonic's `starred`/`unstar`, the `equalizer` WS category, every locale key. The same variant applies to **new** prose: comments, docstrings, docs, commit messages. **What is already written stays** — the tree carries ~580 British spellings in prose across 198 files and ~160 more inside identifiers (`RADIO_FAVOURITES`, `BEHAVIOURAL_FIELDS`, `_from_catalogue`, `--on-grey`), and rewriting 200 files for spelling alone was measured and declined. So a file may hold both variants; that is the accepted state, not drift to fix, and it is why no test can guard this. `program` needs no attention either way: in British English `programme` is a broadcast, never software.

**`portuguese.json` is European Portuguese** (`pt-PT`, the tag `bcp47For` returns — a bare `pt` resolves to Brazil in Intl). Write new Portuguese strings in that variant.

**Address register — one rule for all 8 locales, stated on the string's role, not the language.** A string that **addresses the user** is formal: `vous`/`votre` (FR), `usted` (ES), 3rd person + `o seu` (PT), `Sie`/`Ihr` (DE), `Lei` (IT), 您 (ZH), आप (HI). A string that is an **action label** — a button, a menu entry, a dropdown placeholder, a modal title naming the action — is addressed to nobody and carries **no register**, in any language. A **setting description** describes the function in the 3rd person, subject = the feature. French is the reference implementation of the boundary: `Sélectionner une option` (label) vs `Choisissez votre langue` (sentence addressed to the reader).

The rule is one; **its realisation is per-language, exactly as `vous`/`usted`/`Sie`/`Lei` are.** A label is the infinitive in FR/ES/PT/DE (`Réessayer` · `Reintentar` · `Tentar novamente` · `Erneut versuchen`) — and the **imperative in Italian** (`Salva`, `Annulla`, `Riprova`, `Iscriviti`), which is what every Italian interface ships and what Italian applications whose prose uses `Lei` still put on their buttons. Don't "harmonise" Italian labels onto the infinitive: `Salvare` on a button is not more formal, it is wrong. The register lives in the sentences, which is where `Lei` belongs (`Verifichi che la scheda…`, `la sua libreria`).

English is canonical and **neutral** — `Select your country` signals neither register — so a translator working from it gets no cue, which is how four separate commits each landed a batch in whichever register the author had in mind (ES and DE went formal, FR and PT informal, inside the same files). Enforced by [frontend/tests/i18n/register.test.js](../../frontend/tests/i18n/register.test.js), whose informal-verb list is a denylist: extend it when a new form slips through.
