# Câmera Web

Interface web para uma câmera PTZ com vídeo ao vivo, controle de movimento (ONVIF), fotos e perfis de qualidade. Um único processo Flask abre **uma** conexão RTSP com a câmera, converte para MJPEG com o `ffmpeg` e redistribui para quantos navegadores estiverem assistindo.

```
Câmera ──RTSP (HEVC)──► ffmpeg ──MJPEG/stdout──► worker Python ──► latest_frame
   ▲                                                                   │
   └──ONVIF (PTZ, porta 8899)◄── Flask ◄── navegador ◄── /video_feed ◄──┘
```

## Arquivos

| Arquivo | Função |
|---|---|
| `app.py` | Servidor Flask: worker do ffmpeg, watchdog, pausa automática, PTZ via ONVIF, API |
| `templates/index.html` | Página única (HTML/CSS/JS sem dependências): vídeo, pad PTZ, qualidade, status |
| `detect.py` | Detecção de pessoas na área desenhada (câmera 1); teste: `python3 test_detect.py` |
| `docker-compose.yml` | Serviço `camera-web` (`network_mode: host`, porta 3000, `init: true`, `stop_grace_period: 20s`) e variáveis da câmera |
| `Dockerfile` | `python:3.12-slim` + `ffmpeg`; roda `python app.py` |
| `data/video-settings.json` | Perfil de qualidade escolhido (persistido, vale para todos) |
| `data/buttons.json` | Os 6 atalhos (nome, ícone, GET/POST, URL), editados no card **Atalhos** da página |
| `.env.example` | Modelo do `.env` (credenciais e endereços) |

## Instalação

Requisitos: Linux com Docker e o plugin Compose, internet no primeiro build (baixa o modelo YOLOX-tiny) e uma câmera com RTSP na mesma rede. O PTZ precisa de ONVIF.

1. Baixe o projeto:

   ```bash
   git clone https://github.com/thematheusk3/camera.git
   cd camera
   ```

2. Crie o `.env` e preencha IP, usuário, senha e URL RTSP da câmera:

   ```bash
   cp .env.example .env
   chmod 600 .env
   nano .env
   ```

   A URL RTSP muda conforme o fabricante; procure no manual ou no app da câmera. Se a senha tiver `@`, `:`, `/` ou `#`, codifique esses caracteres na URL (`@` vira `%40`).

3. Crie a pasta das fotos da detecção de pessoas:

   ```bash
   sudo mkdir -p /mnt/ssd/camera-deteccao
   ```

4. Suba:

   ```bash
   docker compose up -d --build
   ```

5. Abra `http://<ip-do-servidor>:3000`.

> **Não exponha a porta 3000 à internet.** O app não tem login: quem abre a página vê e move as câmeras. Use só na rede local ou por VPN (ex.: Tailscale).

O fuso horário (`TZ`) fica no `docker-compose.yml`. O aviso no celular depende de um serviço à parte, não incluído aqui (veja [Detecção de pessoas](#detecção-de-pessoas-câmera-1)); sem ele, desligue o aviso nas opções da detecção. As fotos funcionam do mesmo jeito.

Para ver o que está acontecendo ou atualizar:

```bash
docker logs -f camera-web          # logs (o polling de /api/video_status não aparece)
curl -s localhost:3000/health | jq # diagnóstico completo
git pull && docker compose up -d --build
```

## Configuração (variáveis de ambiente)

IP, porta ONVIF, usuário, senha e URLs RTSP das câmeras ficam em `.env` (permissão 600, fora da imagem via `.dockerignore`), carregado pelo `env_file` do compose. `TZ` e `VIDEO_MODE` continuam no `docker-compose.yml`.

| Variável | Padrão | Descrição |
|---|---|---|
| `CAMERA_IP` | **obrigatório** | IP da câmera (ONVIF/PTZ) |
| `CAMERA_ONVIF_PORT` | `8899` | Porta ONVIF |
| `CAMERA_USER`, `CAMERA_PASSWORD` | **obrigatório** | Credenciais ONVIF (sem padrão no código: o app não sobe sem elas) |
| `CAMERA_RTSP` | **obrigatório** | Stream principal (HEVC 2304×2592, duas lentes empilhadas) |
| `CAMERA_RTSP_SUB` | vazio | Substream 640×720. Se definido, é usado em todos os modos exceto "Alta qualidade" |
| `WEB_PORT` | `3000` | Porta HTTP |
| `VIDEO_MODE` | `balanced` | Perfil inicial, caso não exista `data/video-settings.json` |
| `RTSP_TIMEOUT_SECONDS` | `8` | O ffmpeg desiste de uma leitura parada após esse tempo |
| `STREAM_STALE_SECONDS` | `18` | Watchdog mata o ffmpeg se não houver quadros por esse tempo |
| `STREAM_FROZEN_SECONDS` | `10` | Watchdog mata o ffmpeg se todos os quadros vierem idênticos por esse tempo |
| `STREAM_START_GRACE_SECONDS` | `12` | Tolerância do watchdog logo após iniciar |
| `RETRY_BASE_SECONDS` / `RETRY_MAX_SECONDS` | `2` / `30` | Espera entre reconexões: 2, 4, 8, 16, 30 s… |
| `HEALTHY_RUN_SECONDS` | `10` | Execução com quadros que dure isso zera a contagem de falhas |
| `IDLE_PAUSE` / `IDLE_GRACE_SECONDS` | `true` / `60` | Fecha o RTSP quando ninguém está assistindo |
| `KEEPALIVE_SECONDS` | `2` | Reenvia o último quadro para manter a conexão do navegador viva |
| `ONVIF_TIMEOUT_SECONDS` | `5` | Timeout das chamadas ONVIF |

> **Wi-Fi da câmera é fraco.** O stream principal só entrega cerca de 2 fps. O substream entrega 12 fps. Mantenha o substream como padrão.

## Câmera 2 (opcional)

Se `CAMERA2_IP`, `CAMERA2_USER`, `CAMERA2_PASSWORD` e `CAMERA2_RTSP` estiverem no `.env`, a página mostra o seletor **Câmera 1 | Câmera 2 | Ambas**. A câmera 1 continua sendo a padrão ao abrir.

- A câmera 2 é uma **segunda cópia do módulo `app.py`** carregada com as variáveis `CAMERA2_*` (`load_camera2()`), montada em `/cam2/...` na mesma porta. Ela tem ffmpeg, watchdog, pausa automática, ONVIF e perfil de qualidade próprios (`data/video-settings-cam2.json`). Logs com prefixo `[cam2]`.
- Rotas: as mesmas da tabela da API, com prefixo `/cam2` (`/cam2/video_feed`, `/cam2/api/move/...`, `/cam2/health`...).
- O RTSP da câmera 2 só abre quando alguém escolhe "Câmera 2" ou "Ambas". Sem ninguém assistindo, pausa após 60 s, como a câmera 1.
- Em "Ambas", os controles (PTZ, qualidade, status, foto) valem para a câmera com borda azul. Tocar na outra passa o controle para ela.
- `CAMERA2_INVERT_PAN` (padrão `1`) inverte as setas ◀/▶ como na câmera 1. Use `0` se ela girar ao contrário.

Câmera 2 medida em 16/11/2026: XM (mesmo fabricante), H.264 2304×2592 (principal) e 640×720 (sub), 12 fps nos dois streams, **inclusive com as duas câmeras abertas ao mesmo tempo**. Com as duas ao vivo, o container usou cerca de 36% de 1 núcleo e 150 MB de RAM.

## Webcam (opcional, só visualização)

Se `WEBCAM_URL` (ex.: `http://192.168.1.12:3010`) e `WEBCAM_PASSWORD` estiverem no `.env`, o seletor ganha o botão **Webcam**, e "Ambas" passa a se chamar **1 + 2**.

- A webcam é o app `webcam` (Orange Pi), que exige senha. O navegador não manda o cookie de lá para cá. Por isso este servidor faz o login e repassa o MJPEG em `/webcam/video_feed`, `/webcam/snapshot.jpg` e `/webcam/api/video_status`.
- `WEBCAM_PROFILE` (padrão `media`, 1280×720 10 fps) escolhe o perfil do app webcam: `economia`, `baixa`, `media`, `alta` ou `original`.
- `WEBCAM_LIGHT_URL` (opcional): URL que liga a luz do quarto. Com ela, aparece um botão de lâmpada sobre o vídeo sempre que a webcam estiver na tela; o servidor chama a URL (POST) e a página avisa se respondeu 200 ou não.
- Na webcam, os cartões de PTZ, qualidade e status ficam escondidos.
- **Atenção:** este app não tem login. Quem abre a porta 3000 vê a webcam sem a senha dela.

## Detecção de pessoas (câmera 1)

No card **Pessoas na frente**, desenhe a área no vídeo e salve. Quem entra nela gera uma foto (a próxima, depois de 10 s vazia; tempos ajustáveis). Quem fica 2 s gera também **um** aviso no celular (o próximo, depois de 60 s vazia).

- Usa os quadros do ffmpeg do app (não abre outra conexão). Sem ninguém assistindo, o vídeo **não pausa** enquanto a detecção estiver ligada: cai para o substream a 2 fps e volta ao perfil escolhido quando alguém abre a página.
- Só a região da área é recortada e analisada (YOLOX-tiny, 1 thread). Com a imagem parada, a IA roda só a cada 5 s.
- `data/detect.json` guarda a área e a pasta das fotos. As fotos ficam em `/mnt/ssd/camera-deteccao` por 30 dias, ajustável (expurgo de hora em hora, só arquivos com nome de detecção).
- A página inicial mostra as 9 fotos mais novas; a aba **Detecções** mostra todas, com 24 por página. Lá também se troca a pasta, sempre dentro de `/mnt/ssd` (único disco montado no contêiner); as fotos vão junto.
- **Opções da detecção** (mesma aba): certeza mínima, tempo parado, intervalo entre avisos e fotos, dias guardados, aviso no celular, aviso com prioridade ou simples, espera até o alarme, horário de silêncio do alarme, horário dos avisos. Limites em `LIMITS` no `detect.py`.
- **Testar aviso** manda um aviso na hora, ignorando horário e liga/desliga.
- A pasta não é recriada sozinha: se o SSD não montar, a foto se perde (com `ERRO` no log), mas o aviso no celular sai do mesmo jeito.
- **Ver área no vídeo** desenha a área salva sobre a câmera 1 (tracejada em vermelho se a câmera saiu da posição).
- O log usa `AVISO:` e `ERRO:` para a central de alertas (`/opt/applications/alertas`, porta 8100) registrar cada visita e cada falha.
- Salvar a área grava também a posição da câmera (preset ONVIF `30`, na própria câmera). Se ela girar, a página avisa e **Voltar à posição** a leva de volta (folga mecânica medida: até 7 px na horizontal e 15 px na vertical, em 640×360; deixe margem na área). Durante a volta (10 s), setas, "parar", redesenho e detecção ficam travados para todos. Só a lente de baixo gira; uma área na imagem de cima não sai do lugar.
- O aviso sai pelo **Android Nexus** (`/opt/applications/android-nexus`, `POST http://127.0.0.1:47421/local/alerta`): notificação com a foto, OK e Abrir câmera; no modo prioridade, alarme de 20 s se ninguém responder em 30 s (app 0.5.0; no 0.4.1 o alarme toca na hora), pela rede de casa ou pela Tailscale. O app confirma o recebimento; sem confirmação em 15 s sai um `ERRO` no log. `DETECT_NEXUS_URL` muda o endereço.

## Perfis de qualidade

| Perfil | Fonte | Largura | FPS | Observação |
|---|---|---|---|---|
| Econômico | sub | 480 | 6 | |
| Balanceado | sub | 640 (sem upscale) | 10 | |
| Baixa latência | sub | 720 (sem upscale) | 12 | `nobuffer`, `low_delay`, `probesize 32` |
| Performance | sub | 480 | 1–30 | `fast_bilinear` |
| Alta qualidade | **principal** | 1280 | 1–30 | Exige Wi-Fi forte |

Trocar o perfil reinicia o ffmpeg, vale para todos os espectadores e é salvo em `data/video-settings.json`.

## Funcionamento do vídeo

1. **Worker único** (`ffmpeg_worker`): abre o ffmpeg, lê o stdout, separa os JPEGs (`FFD8…FFD9`) e publica em `latest_frame`.
2. **Clientes** (`/video_feed`): cada aba recebe `multipart/x-mixed-replace`. Se não houver quadro novo, o último é reenviado a cada 2 s. Quando o ffmpeg reinicia, **a conexão do navegador continua aberta**.
3. **Queda**: o stdout do ffmpeg termina, o worker espera com backoff exponencial e reabre a conexão.
   **Parada intencional** (troca de perfil, pausa, `docker stop`): o ffmpeg recebe SIGTERM com o stdout sendo drenado, sai em menos de 1 s e envia o TEARDOWN RTSP para a câmera.
4. **Watchdog**: se o ffmpeg estiver vivo mas sem quadros há `STREAM_STALE_SECONDS`, ou repetindo o mesmo quadro há `STREAM_FROZEN_SECONDS` (ex.: tela verde), ele é encerrado. Teste: `python3 test_watchdog.py`.
5. **Pausa automática**: sem `/video_feed` aberto e sem heartbeat (`/api/video_status?visible=1`, a cada 2 s) por 60 s, o RTSP é fechado. Uma aba escondida por 30 s fecha o próprio vídeo.
6. **Navegador**: se a conexão MJPEG der erro, a página tenta de novo em 1, 2, 4, 8 e 10 s. Se o servidor tiver vídeo mas a aba não estiver recebendo por 2 checagens, a página reconecta.

## API

| Rota | Método | Descrição |
|---|---|---|
| `/` | GET | Página |
| `/video_feed?vid=<id>` | GET | MJPEG ao vivo |
| `/snapshot.jpg[?download=1]` | GET | Último quadro (acorda o stream se estiver pausado) |
| `/api/video_status?vid=&visible=1` | GET | Estado para a interface; também serve de heartbeat |
| `/api/video_mode` | GET/POST | Lê ou altera `{engine, legacy_mode, new_mode, fps}` |
| `/api/move/<up\|down\|left\|right\|zoom_in\|zoom_out>` | POST | `{"speed": 0.05–1}` movimento contínuo |
| `/api/stop` | POST | Para o PTZ |
| `/api/detect` | GET/POST | Estado da detecção; POST altera `{enabled, area}` (pontos de 0 a 1) |
| `/api/detect/return` | POST | Volta a câmera à posição salva com a área |
| `/api/detections?page=N` | GET | Todas as fotos, mais novas primeiro, 24 por página |
| `/api/detect/options` | POST | Opções da detecção |
| `/api/detect/test` | POST | Manda um aviso de teste ao celular |
| `/api/imaging` | GET/POST | Imagem da câmera por ONVIF; POST aplica `{key, value}` (também em `/cam2`) |
| `/api/cameras` | POST | Nome e sentido das setas: `{base, name, invert_pan}` (fica em `data/cameras.json`) |
| `/api/detections/folder` | POST | Troca a pasta das fotos: `{folder}` |
| `/detections/<arquivo>` | GET | Foto de uma detecção |
| `/health` | GET | Métricas: starts, restarts, kills forçados, watchdog, ONVIF, FPS medido |

As setas ◀/▶ da tela são **invertidas de propósito** em relação ao ONVIF por causa da montagem da câmera (`SCREEN_TO_PTZ` no `index.html`).

---

## Diagnóstico: reconexões e demora (sessão de 01/11/2026, 20:59)

### O que aparece no log

Horário local (os timestamps do `docker logs` estão em UTC):

| Hora | Evento | Gap |
|---|---|---|
| 20:58:54 | Container recriado (`up --build`) | |
| 20:59:05 | App sobe; ONVIF dá **timeout** (o servidor fica 5 s sem atender) | 5 s |
| 20:59:12 | 1ª tentativa RTSP | |
| 20:59:21 | `Failed reading RTSP data: Connection timed out`, nova tentativa em 2 s | **≈ 9,6 s** |
| 20:59:23 | 2ª tentativa: conecta, mas fica **12 s sem nenhum quadro** | |
| 20:59:35 | POST `/api/video_mode` (Balanceado → Econômico): `Encerrando FFmpeg...` | |
| 20:59:45 | Página recarregada (`GET /`) | |
| 20:59:46 | Só agora o ffmpeg antigo sai e o POST responde: **11 s travado** | **≈ 11 s** |
| 20:59:46 | Inicia Econômico | |
| 20:59:56 | Primeiro quadro chega ao navegador | **≈ 10 s** |
| 21:00:07 | Cliente desconecta | |
| 21:01:07 | Pausa por ociosidade: `Encerrando FFmpeg...` | |
| 21:01:18 | `FFmpeg não encerrou a tempo. Enviando kill...` | **11 s + SIGKILL** |

As **"2 reconexões"** do card Status equivalem a `ffmpeg_restarts = starts - 1`. Houve 3 starts (20:59:12, 20:59:23 e 20:59:46):
- uma reconexão foi **falha real** (timeout na abertura do RTSP);
- a outra foi a **troca de perfil**. Ela não é falha, mas o contador soma as duas.

A demora sentida vai do clique no perfil (20:59:35) até a imagem (20:59:56): **cerca de 21 s**.

### Medições feitas em seguida (dentro do container, câmera ociosa)

| Teste | Resultado |
|---|---|
| Ping para a câmera | 1,9 ms em média, 0% de perda (rede estável naquele momento) |
| Tempo até o 1º quadro do substream (padrão) | **2,3 s** |
| Idem, com `-analyzeduration 1M -probesize 500k` | **1,6 s** |
| SIGTERM no ffmpeg com stdout sendo lido | sai em 0,2 a 0,3 s |
| SIGTERM no ffmpeg com stdout **sem ninguém lendo** | **não sai em 15 s** (pipe cheio) |

Com a câmera saudável, o 1º quadro chega em cerca de 2 s. Os 10 a 12 s observados indicam que a câmera estava lenta logo depois do deploy (ver causa 2).

### Causas (em ordem de impacto)

**1. Bug confirmado: parar o ffmpeg pelo próprio worker trava 11 s e termina em SIGKILL.**
Quando o worker sai do loop de leitura (`reason = "idle" | "settings" | "restart"`), ele chama `stop_ffmpeg_process(process)` (`app.py:832`) e **para de ler o stdout**. O ffmpeg ainda tenta escrever quadros, o pipe de 64 KB enche e o `write()` bloqueia. Assim ele nunca processa o SIGTERM. Resultado: espera de `RTSP_TIMEOUT_SECONDS + 3` = 11 s, depois `kill`, **sem TEARDOWN RTSP**. A câmera fica com uma sessão órfã, e sessões órfãs já travaram o vídeo dela antes, inclusive no app oficial. Reproduzido isoladamente (tabela acima) e visto no log às 21:01:07.

**2. Provável: o deploy deixa sessão órfã na câmera.**
O `Dockerfile` roda `python app.py` como PID 1 sem tratar SIGTERM. O `docker stop` espera 10 s e manda SIGKILL em tudo, então o ffmpeg morre sem TEARDOWN. Isso bate com o observado logo após o `up --build`: ONVIF e RTSP com timeout, 12 s sem quadros e 10 s até o 1º quadro. Minutos depois, a mesma câmera respondia em 2 s.

**3. A troca de perfil bloqueia a requisição HTTP.**
`restart_video_worker()` chama `stop_ffmpeg_process()` dentro do POST (`app.py:916`), que espera até 11 s. Às 20:59:35 o ffmpeg ainda estava na abertura lenta do RTSP e demorou cerca de 11 s para sair. Durante esse tempo os botões de qualidade ficam desabilitados e nada muda na tela. Por isso a página foi recarregada às 20:59:45.

**4. O backoff cresce mesmo quando o stream estava funcionando.**
`consecutive_failures` só é zerado depois de uma execução de **60 s** com quadros (`HEALTHY_RUN_SECONDS`). Com Wi-Fi fraco, quedas a cada 30 a 50 s contam como falhas seguidas e a espera sobe para 2, 4, 8, 16 e 30 s. A 3ª ou 4ª queda seguida já soma 8 a 16 s de tela congelada só de espera.

**5. Tempo para detectar uma queda.**
Se a câmera para de mandar dados, o ffmpeg leva `RTSP_TIMEOUT_SECONDS` (8 s) para desistir. Se mandar dados mas nenhum quadro decodificável, o watchdog leva até 18 s. Gap total de uma queda ≈ detecção (8 s) + backoff (2 a 30 s) + abertura (≈ 2 s, até 10 s com a câmera lenta).

**6. Menores.**
- A abertura usa o `analyzeduration` padrão do ffmpeg. Reduzir economiza cerca de 0,7 s por (re)conexão (fora do modo Baixa latência).
- O `conectar_onvif()` na inicialização bloqueia o servidor por até 5 s.
- O primeiro PTZ depois de uma falha ONVIF pode levar cerca de 8 s (dois timeouts seguidos; visto às 20:59:46–54).
- O contador "Reconexões" mistura trocas de perfil e retomadas da pausa com falhas reais.

O lado do navegador **não** é o gargalo: a conexão MJPEG continua aberta durante os reinícios do ffmpeg e mostra o último quadro com o aviso "Sinal instável".

### Correções aplicadas (01/11/2026, 21:15)

| # | Correção | Onde | Antes | Depois (medido) |
|---|---|---|---|---|
| 1 | Drenar o stdout enquanto o ffmpeg encerra (`stop_ffmpeg_process(..., drain=True)` no worker) | `app.py` | pausa por ociosidade: 11 s + SIGKILL | **0,2 s**, sem kill |
| 3 | Troca de perfil assíncrona: o POST só sinaliza; o encerramento roda numa thread com o processo capturado | `restart_video_worker()` | POST 11 s | POST **3 ms**, imagem de volta em cerca de 3 s |
| 2 | Handler de SIGTERM/SIGINT (para o worker e encerra o ffmpeg) + `init: true` e `stop_grace_period: 20s` | `app.py`, `docker-compose.yml` | `docker stop` 10 s + SIGKILL | **0,5 s**, exit 0 |
| 4 | `HEALTHY_RUN_SECONDS` de 60 para 10 | `app.py` | quedas a cada 30 a 50 s faziam a espera subir até 30 s | volta para 2 s depois de 10 s de stream saudável |

A 1ª tentativa continua com espera de 2 s, não imediata, para dar tempo à câmera de liberar a sessão anterior.

### Pendente (opcional)

- `-analyzeduration 1000000 -probesize 500000` em todos os modos: cerca de 0,7 s a menos por (re)conexão.
- Separar no `/health` e no card Status as reinicializações intencionais das falhas reais.
- Persistir logs entre deploys (`up --build` recria o container e apaga o `docker logs`).
- `conectar_onvif()` na inicialização ainda bloqueia o servidor por até 5 s se a câmera não responder.
