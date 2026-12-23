# openbot-no3-render-standby

3º nó (standby, prioridade 3) do OpenBot na **Render Free**, em cima da imagem `ghcr.io/nightly-labs/openbot:0.89.0`.

Prioridade de liderança: `fusiora` (1) > `pc-casa` (2) > `no3` (3). O líder único é decidido pelo árbitro
Cloudflare `https://openbot-arbitro.wmm-fusiora.workers.dev` (lease de 45 s, fencing token monotônico).

## Como funciona

- O `ENTRYPOINT` da imagem passa a ser `standby_controller.py` (Python 3 da stdlib, já presente na imagem).
  O OpenBot **não** inicia junto com o contêiner.
- O controlador escuta em `0.0.0.0:$PORT` (padrão `10000`).
- `GET /health` (público, sem segredos), usado pelo health check do Render:

  ```json
  {"node":"render-no3","priority":3,"mode":"standby","arbiter_ok":true,"leader":"fusiora","fencing_token":2,"openbot_running":false}
  ```

- A cada `POLL_INTERVAL` (30 s) consulta `GET /status` do árbitro com `Authorization: Bearer $ARBITER_TOKEN`
  (sem token o árbitro responde 401).
- **Anti-split-brain:** `/opt/OpenBot/app/resources/hosting/openbot-container` fica parado em `standby`.
  Só sobe quando o árbitro concede lease explícito ao `no3` (`holder == "no3"` e lease não expirado).
  Enquanto ativo, renova o lease a cada 15 s; se o lease for perdido, o árbitro ficar inacessível
  ou um nó prioritário voltar a mandar heartbeat, o OpenBot é parado na hora.
- `ACTIVATE_MODE=manual` (padrão): o nó **nunca** pede o lease sozinho. Um operador arma a ativação com
  `POST /activate` (header `Authorization: Bearer <ARBITER_TOKEN>`). `POST /deactivate` volta para standby e libera o lease.
  Motivo: hoje o lease do árbitro pode aparecer expirado mesmo com a Fusiora rodando; pedir o lease só porque
  expirou poderia subir um segundo OpenBot.
- `ACTIVATE_MODE=auto`: pede o lease sozinho quando ele está expirado **e** o witness (`WITNESS_URL`) mostra
  heartbeats velhos de `fusiora` e `pc-casa`. Sem `WITNESS_URL` o modo auto não pede lease.

## Variáveis de ambiente (Render)

| Variável | Obrigatória | Padrão | Observação |
|---|---|---|---|
| `ARBITER_TOKEN` | sim | — | segredo; colar só no painel do Render, nunca no repositório |
| `ARBITER_URL` | não | `https://openbot-arbitro.wmm-fusiora.workers.dev` | |
| `ARBITER_NODE` | não | `no3` | nome que o árbitro aceita para o 3º nó |
| `NODE_PUBLIC_NAME` | não | `render-no3` | nome mostrado em `/health` |
| `PORT` | não | `10000` | o Render define sozinho |
| `POLL_INTERVAL` | não | `30` | segundos |
| `ACTIVATE_MODE` | não | `manual` | `manual` ou `auto` |
| `WITNESS_URL` | não | — | health do witness com heartbeats (necessário para `auto`) |
| `PRIMARY_STALE_S` | não | `180` | idade máxima do heartbeat para considerar nó prioritário vivo |

## Deploy no Render

1. New > Web Service > **Public Git Repository**: URL deste repositório.
2. Language/Runtime: **Docker**; plano **Free**; Health Check Path: `/health`.
3. Environment: adicionar `ARBITER_TOKEN` (e as opcionais desejadas).
4. Depois do deploy, conferir `https://<serviço>.onrender.com/health`: deve mostrar `"mode":"standby"` e `"openbot_running":false`.

## Limitações conhecidas

- O plano Free do Render dorme após ~15 min sem tráfego; um ping externo periódico em `/health` mantém acordado.
- O plano Free tem 512 MB de RAM e disco efêmero, e o OpenBot (Electron + Xvfb + user namespace) pode não
  conseguir iniciar ali. O modo standby não depende disso: o `/health` funciona mesmo assim.
- O disco é efêmero: o 3º nó não guarda estado próprio entre reinícios.
