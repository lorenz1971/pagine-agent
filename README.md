# pagine-agent

Pubblica post programmati sulle pagine Facebook SdS, CdL, RdP e A-C (Anna Cibotti). Gira su GitHub Actions ogni 10 minuti.

## Come funziona

- Il registro (`reg2026.csv`) e i media (`Images`, `Video`, `Text`) stanno su Google Drive, in una cartella per pagina.
- Un post esce solo se nel registro la colonna `APPROVATO` vale `sì`, e l'orario `ORA` è passato.
- Lo stato di ogni post sta in `state/<TAG>.json`, committato dopo ogni ciclo: nessun post esce due volte.
- Se un post è in ritardo di più di 30 minuti rispetto all'orario, viene saltato.
- Se un post fallisce, si ritenta dopo 30 minuti, solo nello stesso giorno.

## Configurazione

- `config/pages.json`: pagine, ID, cartelle Drive, nomi dei segreti.
- Segreti (Settings → Secrets and variables → Actions):
  - `FB_TOKEN_SDS`, `FB_TOKEN_CDL`, `FB_TOKEN_PROVA` (RdP), `FB_TOKEN_AC`: token di Pagina
  - `NTFY_TOPIC`: avvisi sul cellulare; `NTFY_TOPIC_AC` (facoltativo) manda gli avvisi di A-C a un topic a parte
  - `SDV_DISPATCH` (facoltativo): token di Roberta per avviare il suo agente SdV a ogni giro
  - `GDRIVE_SA_JSON`: chiave JSON del service account Google
  - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`: avvisi (opzionali)


## Threads

La piattaforma di ogni post la decide la colonna `PIATTAFORME` del registro (`facebook`, `instagram`, `threads`, separati da virgola). Threads pubblica righe `Testo` (solo testo) e `Post` (testo + immagine da `Images/`), massimo 500 caratteri compresi gli hashtag; il link del primo commento diventa una risposta al post. Video e caroselli vengono saltati su Threads.

Una pagina pubblica su Threads solo se in `config/pages.json` ha `"threads_user_id"` (ID dell'account Threads) e il secret indicato in `"threads_token_env"` contiene un token utente Threads valido. Senza `threads_user_id` le righe `threads` vengono saltate con «Threads non configurato».

Secret: `THREADS_TOKEN_SDS`, `THREADS_TOKEN_CDL`, `THREADS_TOKEN_RDP`, `THREADS_TOKEN_AC` (token utente Threads, facoltativi) e `GH_SECRETS_TOKEN` (token GitHub fine-grained con «Secrets: read and write» su questo repo). Il token Threads scade dopo 60 giorni: il workflow `threads-token` lo rinnova ogni lunedì e riscrive il secret; se fallisce manda un avviso su ntfy (`NTFY_TOPIC`).

## Prove in locale

```
pip install -r requirements.txt pytest
python -m pytest -q
python -m pagine_agent --local-root <cartella> --only SdS --dry-run --now 2026-11-26T19:30:00+01:00
```

`<cartella>` deve contenere una sottocartella per pagina (es. `SdS/`) con `reg2026.csv`, `Images/`, `Video/`, `Text/`. Le prove con `--dry-run` non pubblicano e non scrivono lo stato.

## Web app

Gestione di approvazioni, testi, orari e stato dei post, da browser.

- Avvio: `uvicorn webapp.app:app --host 0.0.0.0 --port $PORT` (su Render o Fly.io).
- Variabili d'ambiente: `APP_USER`, `APP_PASSWORD`, `GDRIVE_SA_JSON` (con permesso di scrittura sulle cartelle Drive), `GITHUB_TOKEN` (token fine-grained, solo contenuti di questo repository), `GITHUB_REPO` (`lorenz1971/pagine-agent`).
- Ospite in sola lettura: `GUEST_USER`, `GUEST_PASSWORD`. Con `GUEST_PAGES` (es. `A-C`) l'ospite vede solo quelle pagine (accesso di Anna Cibotti).
- Il registro su Drive è la fonte unica per approvazioni, testi e orari. La copia su OneDrive non va più modificata a mano.
- Se due modifiche arrivano insieme, la web app rifiuta la seconda con un errore "ricarica la pagina".
