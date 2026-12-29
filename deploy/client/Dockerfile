FROM node:22-bookworm@sha256:9e8b1147e80ab337b0f2f41bfac690fea276ca07260da6131096cee403152d63 AS tools
RUN npm install -g @openai/codex@0.180.0 @anthropic-ai/claude-code@2.1.358 && codex --version && claude --version
FROM python:3.12-bookworm@sha256:1881c05f01b230414fa4b1fc23f0ac4890a34d1ebdfddbf8e06324dc0bf02ff3
COPY --from=tools /usr/local/bin/node /usr/local/bin/
COPY --from=tools /usr/local/lib/node_modules/@openai /usr/local/lib/node_modules/@openai
COPY --from=tools /usr/local/lib/node_modules/@anthropic-ai /usr/local/lib/node_modules/@anthropic-ai
RUN ln -s ../lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex && ln -s ../lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude && codex --version && claude --version

RUN useradd --create-home --uid 1000 agent
COPY pyproject.toml README.md /build/
COPY src/knowitall2 /build/src/knowitall2
RUN pip install --no-cache-dir /build
ENV HOME=/home/agent
USER agent
WORKDIR /home/agent
HEALTHCHECK --interval=30s --timeout=15s --start-period=45s CMD ["knowitall2","headless","live"]
CMD ["knowitall2","headless","run"]
