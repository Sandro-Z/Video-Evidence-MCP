# Video Evidence MCP

A self-hosted MCP server for checking what a public YouTube or Bilibili video shows and when it happens. Give it a video link and a question. It returns timestamped transcript excerpts, sampled frames, and a WebP contact sheet when available. The ChatGPT or Codex client uses that evidence to write the answer.

## Run locally

On a Linux host with Docker Compose, clone the repository and start the API, Redis, and one worker. The first build installs the media and browser dependencies. Persistent data lives under `/data/video-evidence-mcp`.

```bash
git clone https://github.com/Sandro-Z/Video-Evidence-MCP.git
cd Video-Evidence-MCP
test -e .env || cp .env.example .env
sudo ./scripts/prepare_data_dir.sh /data/video-evidence-mcp
sudo docker compose build mcp
sudo docker compose up -d --wait redis mcp worker
curl --fail http://127.0.0.1:8787/healthz
curl --fail http://127.0.0.1:8787/readyz
```

Connect a Streamable HTTP MCP client to `http://127.0.0.1:8787/mcp`. The server process listens on `0.0.0.0:8787` by default. The private Compose profile publishes that port on the host's loopback interface and keeps Redis on the container network. With `AUTH_MODE=none`, the server accepts loopback sources by default. To check tool discovery on the host, run the MCP Inspector with Node.js installed.

```bash
npx -y @modelcontextprotocol/inspector@latest --cli \
  http://127.0.0.1:8787/mcp --transport http --method tools/list
```

## Check a passage in a video

For example, to find where a repair video shows a brake adjustment, start with its canonical video URL and ask *“When does the mechanic adjust the brake, and what moves in the frame?”* If you need a source first, search for one with `search_videos`.

| Tool | Input | What to do with the result |
| --- | --- | --- |
| `search_videos` | `query`, optionally `platforms` or `max_results` | Select a YouTube or Bilibili result and use its video URL. |
| `start_video_analysis` | `url` and `question` | Keep the returned `job_id`. A worker processes the job in the background. |
| `get_video_analysis` | `job_id` | Poll for completion. Read the evidence and warnings, then take the `analysis_id` from the evidence. |
| `get_video_window` | `analysis_id`, `start_seconds`, `end_seconds`, and `question` | Inspect the transcript and frames around a particular moment before citing it. |

The worker tries platform captions first and can transcribe audio locally with faster-whisper. FFmpeg samples frames, including scene changes. OCR reads Chinese and English on-screen text. A brief action can fall between samples, and a caption can mishear a name. Check the relevant time window when a claim depends on either.

Temporary video files are removed after processing. The evidence cache holds the excerpts and thumbnails used for later inspection.

## Connect ChatGPT or Codex

| Client | Connection |
| --- | --- |
| Local MCP client | Use the loopback endpoint above. The server and client must be able to reach the same loopback interface. |
| ChatGPT through a private tunnel | Use OpenAI Secure MCP Tunnel to connect the loopback server to your workspace over outbound HTTPS. |
| Codex with the repository plugin | From the checkout, run `codex plugin marketplace add "$PWD"`. Install `video-evidence` from that marketplace and start a new chat. |
| Remote client with OAuth | Use Caddy and the public Compose profile. Choose the OAuth proxy for an OIDC web app or connect an MCP-compatible issuer directly. |

The repository includes the [Codex plugin](plugins/video-evidence/) and a separate [uploadable ChatGPT Skill](dist/video-evidence-on-request.zip). A client still needs an active MCP connection to call the tools.

<details>
<summary>Set up a private ChatGPT tunnel</summary>

1. Create a tunnel for the intended Platform project and ChatGPT workspace. Give its runtime credential **Tunnels Read + Use**. [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels)
2. Install the official `tunnel-client` binary at `deploy/tunnel/tunnel-client` and make it executable. Use the [environment template](deploy/tunnel/tunnel.env.example) to prepare `/etc/video-evidence-mcp/tunnel.env` with mode `0600`.
3. Initialize the `video-evidence` profile using [init-profile.sh](deploy/tunnel/init-profile.sh). Run it with the tunnel environment loaded and with `tunnel-client` on the path. The script points the tunnel at the local MCP endpoint and runs `doctor`.
4. For a persistent deployment, adapt the checkout path, service user, and working directory in the [Compose unit](deploy/systemd/video-evidence-compose.service) and [tunnel unit](deploy/systemd/video-evidence-tunnel.service) before enabling them.
5. In the target ChatGPT workspace, enable developer mode if required, add a **Tunnel** connection, and select the tunnel. Confirm that all four tools appear. Refresh tool discovery after changing their schemas. [Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

</details>

<details>
<summary>Public HTTPS and OAuth · 公网部署</summary>

公网入口为 `https://你的域名/mcp`，使用 Streamable HTTP。Caddy 在宿主机的 80 和 443 端口接入，将请求转发到监听 `0.0.0.0:8787` 的 `mcp-public` 服务。将域名的 DNS 记录指向主机，并确保 Caddy 可以完成证书验证及接收 HTTPS 请求。

### 使用 OAuth 代理

在身份提供商中注册一个 OIDC Web 应用，启用授权码及 PKCE，将回调地址设为 `https://你的域名/auth/callback`，并设置有权登录的用户或组织。将以下配置写入本机的 `.env`，同时填入该应用的 `OAUTH_CLIENT_SECRET`。

```dotenv
DOMAIN=mcp.example.com
MCP_PUBLIC_AUTH_MODE=oauth
OAUTH_CONFIG_URL=https://login.example.com/.well-known/openid-configuration
OAUTH_CLIENT_ID=your-oidc-client-id
OAUTH_SCOPES=openid
```

代理验证签发给 Web 应用的 ID 令牌，并向 MCP 客户端签发绑定此服务地址的访问令牌。支持远程 MCP OAuth 的客户端可填写 `https://你的域名/mcp`，使用客户端 ID 元数据文档（CIMD）或动态客户端注册（DCR），再以授权码和 PKCE 登录。[MCP 授权规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)

### 直接使用兼容 MCP 的身份提供商

设置 `MCP_PUBLIC_AUTH_MODE=oidc`、`DOMAIN`、`OIDC_ISSUER`，以及专用于此 MCP 服务的 `OIDC_AUDIENCE`。身份提供商负责客户端注册、用户登录和签发 JWT 访问令牌。默认权限范围为 `video:read`，可用 `OIDC_REQUIRED_SCOPES` 调整。可用 `OIDC_JWKS_URL` 覆盖签名密钥发现地址。

### 启动并检查

首次部署时，先按 [本机启动步骤](#run-locally) 准备宿主机数据目录。

```bash
docker compose --profile public build mcp-public
docker compose --profile public up -d caddy worker-public
```

验证 `/healthz` 返回 200，以及未携带访问令牌的 `/mcp` 请求返回带 `WWW-Authenticate` 的 401。

</details>

## Platform access and troubleshooting

| Symptom | What to check |
| --- | --- |
| A YouTube job returns `authentication_required` | YouTube may require a signed-in session from the server's network. The worker reports the restriction. For authorized account access, see the optional cookie-file setup below. |
| Bilibili search returns HTTP 412 | Bilibili rejected the search session. Give it time before retrying. A known canonical video URL can still be submitted independently of search. |
| Inspector cannot connect, or a job stays queued | Check `/readyz` and the worker and Redis status. Use `127.0.0.1:8787` on the host for local discovery. |
| The first transcription takes longer than later jobs | The worker downloads the ASR model on first use. Check its logs, network access, and available disk space. |
| Public hostnames resolve into `198.18.0.0/15` | If the host intentionally uses a trusted DNS proxy in that range, review `TRUSTED_DNS_PROXY_CIDR` in [.env.example](.env.example). Leave the override unset on ordinary networks. |

<details>
<summary>Use a YouTube cookie file with yt-dlp</summary>

Use an account session you are authorized to use and a Netscape-format cookie file. Keep it in the service's private secrets directory with mode `0600`. The Compose services mount that directory read-only.

```bash
sudo install -o 10001 -g 10001 -m 0600 /path/to/youtube-cookies.txt \
  /data/video-evidence-mcp/secrets/youtube-cookies.txt
```

Set `YOUTUBE_COOKIES_FILE=/run/secrets/video-evidence-mcp/youtube-cookies.txt` in the local `.env` and recreate the affected services. Keep the cookie contents on the host. Authentication gates, CAPTCHAs, and content restrictions can still limit the result.

</details>

## Maintenance

Evidence metadata is stored in `app/video-evidence.sqlite3` under the data root. The `app/cache/`, `redis/`, and `models/` directories hold cached evidence, queue state, and downloaded models. Stop the services for a filesystem backup, or use SQLite's backup API for a live database copy. `docker compose down` preserves the bind-mounted data.

```bash
sudo docker compose logs --tail 100 mcp worker
sudo docker compose exec mcp video-evidence-cache cleanup --dry-run
```

Review the dry run before running `video-evidence-cache cleanup`. The preview lists the cached evidence artifacts that qualify for removal.

<details>
<summary>Development checks and runtime upgrades</summary>

Run lint, type checks, and the test suite inside the application image.

```bash
sudo docker compose run --rm --no-deps mcp ruff check .
sudo docker compose run --rm --no-deps mcp mypy src
sudo docker compose run --rm --no-deps mcp pytest
```

The in-memory protocol smoke test is [scripts/mcp_smoke.py](scripts/mcp_smoke.py). The live checks below also contact the video platforms. Their reports under `test-results/` distinguish a completed check from a blocked request.

```bash
RUN_LIVE_TESTS=1 pytest -m live -vv
python scripts/live_smoke.py
python scripts/live_analysis_smoke.py
```

Keep [uv.lock](uv.lock), the browser runtime, and the container image in sync when updating dependencies.

```bash
# All Python dependencies, including yt-dlp/faster-whisper/RapidOCR
sudo docker run --rm -e UV_CACHE_DIR=/app/.uv-cache -v "$PWD:/app" -w /app \
  ghcr.io/astral-sh/uv:python3.12-bookworm-slim lock --upgrade

# Rebuild the image and restart the private stack.
sudo docker compose build --pull --no-cache mcp
sudo docker compose up -d --wait redis mcp worker
```

</details>

[License](LICENSE)
