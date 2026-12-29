# Agente WhatsApp com IA

Agente de IA para WhatsApp construído com Claude (Anthropic), FastAPI, Redis e Z-API.

## Funcionalidades base

- Responde mensagens de texto
- Transcreve áudios automaticamente (Groq Whisper)
- Lê e analisa PDFs e planilhas Excel
- Memória persistente por usuário (Redis)
- Painel admin com visualização de conversas
- Prompt editável pelo painel — sem redeploy
- Arquivos de referência injetados no prompt automaticamente

## Funcionalidades de monetização (opcionais)

- **Freemium/Premium** — controle de acesso por número de WhatsApp
- **Assinaturas mensais** — integração com Mercado Pago (planos recorrentes)
- **Agendamento de consultas/sessões** — calendário com slots disponíveis, bloqueio de datas
- **Pagamento de sessão avulsa** — Checkout Pro do Mercado Pago
- **Confirmação automática por WhatsApp** — após pagamento aprovado
- **Painel de agenda** — CRUD completo, bloqueio de datas e horários, configuração de valores

---

## Variáveis de ambiente

### Obrigatórias

| Variável | Descrição |
|----------|-----------|
| ANTHROPIC_API_KEY | Chave da API da Anthropic |
| GROQ_API_KEY | Chave da API do Groq (transcrição de áudio) |
| AGENT_NAME | Nome do agente |
| AGENT_MODEL | Modelo do Claude (padrão: claude-haiku-4-5-20251001) |
| ZAPI_INSTANCE_ID | Instance ID da Z-API |
| ZAPI_TOKEN | Token da Z-API |
| ZAPI_CLIENT_TOKEN | Client Token da Z-API |
| REDIS_URL | URL do Redis |
| ADMIN_USER | Login do painel admin |
| ADMIN_PASS | Senha do painel admin |
| BASE_URL | URL pública do servidor (ex: https://seuagente.up.railway.app) |

### Opcionais — Monetização com Mercado Pago

| Variável | Descrição |
|----------|-----------|
| MP_ACCESS_TOKEN | Access Token da aplicação de Assinaturas (MP) |
| MP_PUBLIC_KEY | Public Key da aplicação de Assinaturas (MP) |
| MP_PLAN_ID | ID do plano de assinatura criado no MP |
| MP_ACCESS_TOKEN_CONSULTA | Access Token da aplicação de Checkout Pro (MP) |
| LINK_PAGAMENTO | Link externo de pagamento (opcional, sobrescreve o gerado automaticamente) |

---

## WhatsApp: Z-API ou Evolution API (teste em paralelo)

O número principal (agente de vendas) pode falar pela Z-API (padrão) ou pela Evolution API
(open source, roda num servidor nosso). Troca por variável, sem mexer no código. As clínicas
continuam na Z-API, cada uma com a sua instância. Código em `whatsapp_provedor.py`.

| Variável | Descrição |
|----------|-----------|
| WHATSAPP_PROVEDOR | `zapi` (padrão) ou `evolution`: quem envia e quem tem as mensagens respondidas |
| EVOLUTION_URL | Endereço do servidor da Evolution (ex.: https://evolution-xxxx.up.railway.app) |
| EVOLUTION_API_KEY | `AUTHENTICATION_API_KEY` do servidor da Evolution |
| EVOLUTION_INSTANCE | Nome da instância criada na Evolution |
| EVOLUTION_WEBHOOK_TOKEN | Opcional. Se preenchido, o webhook da Evolution precisa vir com `?token=<valor>` |
| WHATSAPP_CHECAGEM_MIN | De quantos em quantos minutos checar a conexão (padrão 5) |

**Webhook da Evolution:** apontar a instância para `{BASE_URL}/webhook?token=<EVOLUTION_WEBHOOK_TOKEN>`
com os eventos `MESSAGES_UPSERT`, `CONNECTION_UPDATE` e `QRCODE_UPDATED`. Ligar "Webhook Base64"
para áudio e PDF chegarem junto (se não ligar, o servidor busca na Evolution).

**Medição:** `/admin/whatsapp` mostra, para cada provedor configurado: se está conectado, quantas
quedas, minutos fora, maior queda, % no ar, envios ok e com falha e mensagens recebidas. A conexão
é checada a cada 5 minutos e também pelos avisos da própria Evolution. Quando um provedor cai,
a equipe recebe aviso (AVISO_EMAIL / AVISO_WHATSAPP) uma vez e outro quando volta.

Se o provedor que **não** está ativo receber uma mensagem, ela só é contada (não é respondida),
para dar para comparar os dois sem responder duas vezes.

**Subir a Evolution no Railway:** template `evolution-api-whatsapp` (Evolution v2.3.7 + Postgres +
Redis, cerca de US$ 5 a 10 por mês). Depois: abrir `<domínio>/manager`, criar a instância, ler o
QR Code com o WhatsApp do número de teste e preencher as variáveis acima no serviço do agente.

---

## Deploy

Start Command:
```
uvicorn main:app --host 0.0.0.0 --port $PORT
```

---

## Painel admin

Acesse `/admin` com o login e senha configurados nas variáveis.

| Rota | Descrição |
|------|-----------|
| `/admin` | Lista de usuários com status freemium/premium |
| `/admin/assinaturas` | Gerenciar assinaturas — ativar, desativar, criar manualmente |
| `/admin/agenda` | Gerenciar agendamentos, bloqueios e configurações |
| `/admin/consultas` | Interessados em consulta que o bot registrou |
| `/admin/prompt` | Editar o prompt do agente |
| `/admin/arquivos` | Upload de arquivos de referência para o prompt |

---

## Rotas públicas

| Rota | Descrição |
|------|-----------|
| `/` | Status do agente |
| `/pagamento` | Página de assinatura Premium |
| `/pagamento/obrigado` | Retorno após pagamento da assinatura |
| `/consulta` | Página de agendamento de sessão/consulta |
| `/consulta/checkout` | Cria preferência no MP e redireciona para pagamento |
| `/consulta/obrigado` | Retorno após pagamento da sessão |
| `/webhook` | Webhook da Z-API (mensagens WhatsApp) |
| `/webhook/mercadopago` | Webhook do Mercado Pago (pagamentos e assinaturas) |

---

## Como ativar a monetização

### 1. Criar as aplicações no Mercado Pago

Acesse developers.mercadopago.com.br e crie duas aplicações separadas:

**Aplicação 1 — Assinaturas:**
- Produto: Assinaturas (Suscripciones)
- Copie o Access Token e o Public Key
- Crie o plano de assinatura e copie o Plan ID

**Aplicação 2 — Consultas/Sessões avulsas:**
- Produto: Checkout Pro
- Copie o Access Token

### 2. Adicionar variáveis no Railway

```
MP_ACCESS_TOKEN=seu_token_assinaturas
MP_PUBLIC_KEY=sua_public_key
MP_PLAN_ID=id_do_plano
MP_ACCESS_TOKEN_CONSULTA=seu_token_checkout_pro
```

### 3. Configurar webhooks no Mercado Pago

Em cada aplicação, vá em Webhooks e adicione:
```
https://SEU-DOMINIO.up.railway.app/webhook/mercadopago
```

Para a aplicação de Assinaturas: ative eventos de **Assinaturas**.
Para a aplicação de Consultas: ative eventos de **Pagamentos**.

### 4. Configurar o prompt com {STATUS} e [LINK_PAGAMENTO]

O sistema injeta automaticamente no prompt:
- `{STATUS}` → `FREEMIUM` ou `PREMIUM` conforme o número do usuário
- `[LINK_PAGAMENTO]` → link de assinatura gerado automaticamente

Exemplo de trecho de prompt para freemium:
```
Quando STATUS = FREEMIUM, entregue uma dica gratuita e convide para o Premium:
"Para orientacoes completas, acesse o plano Premium: [LINK_PAGAMENTO]"
```

### 5. Configurar a agenda

Acesse `/admin/agenda` e:
- Defina os horários disponíveis
- Configure o valor da sessão
- Bloqueie datas ou horários indisponíveis

No prompt, adicione o link da agenda para o bot enviar quando solicitado:
```
Se o usuario quiser agendar uma sessao, envie:
"Para agendar, acesse: https://SEU-DOMINIO.up.railway.app/consulta"
```

---

## Fluxo completo de pagamento

### Assinatura mensal
1. Bot envia `[LINK_PAGAMENTO]` para o usuário
2. Usuário assina no Mercado Pago
3. MP envia webhook para `/webhook/mercadopago`
4. Sistema ativa o número automaticamente
5. Bot envia mensagem de boas-vindas Premium

### Sessão avulsa
1. Bot envia link `/consulta` para o usuário
2. Usuário escolhe data e horário na página
3. Sistema reserva o slot e redireciona para o MP
4. Usuário paga via Checkout Pro
5. Sistema confirma o agendamento e envia detalhes por WhatsApp

---

## Estrutura de dados no Redis

| Chave | Descrição |
|-------|-----------|
| `historico:{telefone}` | Histórico de mensagens por usuário |
| `assinatura:{telefone}` | Status e dados da assinatura |
| `agendamento:{data}_{hora}` | Dados de cada agendamento |
| `bloqueio:{data}_{hora}` | Horário bloqueado |
| `bloqueio:{data}_dia` | Dia inteiro bloqueado |
| `consulta:{telefone}` | Interesse em consulta registrado pelo bot |
| `config:agent_prompt` | Prompt editável pelo painel |
| `config:agenda` | Configurações de horários e valor |
| `config:arquivo:{nome}` | Arquivos de referência do prompt |

---

## Prompt em 3 partes e nichos (nichos.py, admin_nichos.py)

Em `/admin/nichos`:
- **Parte 1** (tom e diretriz geral): um texto só, para todos os nichos. Entra no começo do prompt do atendimento das clínicas e do número de vendas. `{negócio}` vira o nome da clínica.
- **Nichos**: cada um guarda nome no plural, como chamam quem compra, negócio fictício da demonstração, frases do nicho, **Parte 2** (fluxo de prospecção), **Parte 3** (manual do atendimento) e as perguntas da ativação. Dá para colar o texto ou subir o `.txt`.
- A Parte 2 é gravada como o arquivo `nicho_{id}` que a prospecção já usa. A Parte 3 entra no atendimento das clínicas do nicho e na demonstração do número de vendas.
- Cada clínica tem um nicho (padrão `dentistas`), escolhido em `/admin/clinicas/{slug}`.

Atendimento = Parte 1 + Parte 3 + ficha da clínica + regras da agenda e do encaminhamento. Enquanto a Parte 1 ou a Parte 3 estiverem vazias, vale o texto que já estava no código.

### Ativação e ficha pelo WhatsApp (dono.py)

O "WhatsApp da recepção" da clínica é tratado como o dono: o que ele manda para o número da clínica não vira conversa de paciente.
- **Ativação:** na primeira conexão (ou pelo botão em Configurações), o assistente manda 7 perguntas, uma por vez. As perguntas vêm do nicho (campo "Perguntas da ativação", uma por linha) ou do padrão. Endereço e horários já conhecidos vão como sugestão para só confirmar; preço, condição e pagamento nunca são sugeridos.
- **Depois:** "a consulta agora é R$ 180" ou "pode usar emoji" atualizam a ficha. Mensagem do dono que não é mudança de ficha segue como conversa normal.
- Ficha nova: primeiro preço, condição antes de marcar, como o paciente marca, emoji (desligado por padrão).

### Biblioteca de respostas (biblioteca.py)

- O nicho tem uma biblioteca de modelos (admin, campo "Biblioteca"). A clínica adota, edita ou cria respostas em `/painel/respostas`. Só as aprovadas entram no prompt, com data e quem aprovou.
- Quando o assistente não sabe, escreve `[DUVIDA: ...]`, avisa o paciente ("Vou confirmar e te respondo...") e segue atendendo. O responsável recebe a dúvida (com a sugestão do modelo, se houver), responde, o assistente leva a resposta ao paciente e pergunta "Posso responder sempre assim?". Uma pergunta por vez para o responsável.

### Quais conversas o assistente assume (contatos.py)

- Só quem nunca falou direto com o dono, ou não fala há mais de 6 meses. Mensagem pelo celular da clínica marca `ultimo_dono_em`; para contato novo, o histórico da Evolution é consultado.
- Conversa claramente pessoal na primeira mensagem: não responde, avisa o dono e exclui o contato para sempre. No painel da conversa: "Nunca atender este contato" / "Voltar a atender".

### Google Agenda (opcional: google_agenda.py, painel_google.py)

A agenda principal é a nossa. Na Agenda do painel aparece "Integrar com o Google Agenda": com ele, cada consulta marcada, remarcada ou cancelada vai para o Google, e compromissos "ocupados" do Google ocupam o horário aqui (de todos os profissionais ou de um só).

Para ligar: no Google Cloud, criar um cliente OAuth "Aplicativo da Web", ligar a Google Calendar API, cadastrar o retorno `{APP_URL}/painel/google/retorno` e pôr no Railway `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET`. Sem elas o botão não aparece. Enquanto o app estiver em "teste" no Google, só os e-mails cadastrados como testadores conseguem conectar.

### Resumo semanal, retomadas e oportunidades (rotinas.py, oportunidades.py)

Rodam a cada 5 minutos (loop ligado no `startup` do main.py):
- **Sábado 12h:** resumo da semana para o WhatsApp da recepção (preocupações = conversas novas no horário × 3 + fora × 4; horas = 168 − horas de funcionamento + 20% delas; resultado = agendamentos, na frase do nicho; "Contatos perdidos: 0" só quando for verdade). Junto, no máximo uma sugestão de oportunidade.
- **Segunda 8h:** mensagem curta, sem números.
- **Retomada do paciente** que parou antes de marcar: 2h depois, depois a manhã seguinte, depois conta como "parou no meio". Só em horário de atendimento, no máximo uma por dia, e não retoma quem já tem consulta, pedido ou dúvida esperando o responsável.
- **Oportunidades:** o assistente marca `[OPORTUNIDADE: chave | detalhe]`; na primeira semana de cada gatilho só conta; depois sugere no resumo; com o SIM do dono, a regra entra no prompt da clínica. `[AVISAR: ...]` avisa o responsável sem pausar a conversa.

O horário de funcionamento vem da agenda dos profissionais (sem agenda: seg a sex 8h–18h).

### Prospecção com os textos da Parte 2 (main.py)

- Isca, ramos lento e rápido, perguntas extras, resposta à isca e fechamento da demonstração seguem a Parte 2 de dentistas. "Oi, boa tarde!" vira a saudação da hora.
- Demonstração: depois de `DEMO_TROCAS` (padrão 3) respostas, o sistema pergunta "Quer continuar?". A conversão (2 opções, com 😉) só sai quando a pessoa pede para saber como funciona: o assistente marca `[CONVERSAO]`.
- Nutrição do lead que parou: uma retomada de onde parou (1 dia; 2 dias depois da conversão), D+3, D+7 (com a média de resposta da cidade, se houver 3 ou mais medições) e, no fim, aviso para a equipe mandar o áudio do CEO. Só em horário comercial, uma por dia; quem responde volta para o começo; SAIR, "pagou" e conversa com a equipe param tudo.
- Se o admin já salvou um texto próprio de isca ou de conversão, ele continua valendo: troque nas telas de leads.

### Envio das iscas: limite, intervalo e fila (envio_iscas.py)

- "Enviar isca" em `/admin/leads` põe o lead na fila. Sai uma por vez: até 10 por dia (padrão), com intervalo sorteado de 5 a 15 min, em dia útil das 8h às 19h (sem feriado nacional) e dentro do horário que o Google Maps informou. Lead sem horário conhecido segue só o horário comercial.
- Limite e intervalo mudam no card "Envio das iscas", sem publicar de novo. "Pausar envios" para iscas, toque de 24h e nutrição; a pausa liga sozinha, com aviso à equipe, se uma isca não sair.
- Toque de 24h e nutrição usam o mesmo intervalo e o horário do lead, mas não contam no limite do dia.
- **Saída da lista:** "pare", "sair", "me tira da lista" e parecidos bloqueiam sempre. "Não, obrigado" e "não quero" bloqueiam na isca, no toque, no começo da demonstração e depois de um lembrete; quando a pessoa já está respondendo como paciente, não bloqueiam: só param os lembretes automáticos.

### Limite de mensagens do plano

Cada mensagem do assistente conta em `cl:{slug}:msgs:{AAAA-MM}`. O limite fica no card Plano de `/admin/clinicas` (padrão 12.000 por mês, ou `LIMITE_MENSAGENS_MES`); acima dele, R$ 0,02 por mensagem. A página da clínica no admin mostra o uso do mês, e a equipe recebe um aviso (uma vez por mês) quando uma clínica passa do limite.

---

## Área da clínica (clinicas.py)

Atendimento de pacientes por clínica, com login próprio. Fica em `clinicas.py` e não mexe no fluxo de prospecção (`/webhook`, `/admin/leads`, `/api/leads`).

| Rota | Descrição |
|------|-----------|
| `/entrar` | Login da clínica (e-mail e senha; o login já identifica a clínica) |
| `/painel` | Status do WhatsApp, liga/desliga do assistente, contadores, fila "esperando a equipe", últimas conversas |
| `/painel/conversa/{tel}` | Conversa completa, assumir / devolver ao assistente |
| `/painel/agendamentos` | Pedidos de agendamento anotados pelo assistente |
| `/painel/configuracoes` | Clínica, profissionais, horários, convênios e regras. Geram o prompt |
| `/admin/clinicas` | (admin) Cadastrar clínica, acessos e Z-API de cada uma |
| `/webhook/clinica/{slug}/{chave}` | Webhook da Z-API de cada clínica |

Para ligar uma clínica: criar em `/admin/clinicas` com os dados da instância Z-API dela, clicar em "Configurar isso na Z-API automaticamente" (ou colar o webhook e ligar "notificar as enviadas por mim" no painel da Z-API), preencher as configurações e ligar o assistente.

Variáveis opcionais: `CLINICA_MODEL` (padrão: `AGENT_MODEL`), `CLINICA_DEBOUNCE_SEGUNDOS` (padrão 10). Dados no Redis com prefixo `cl:`.

### Conta própria da clínica (criar conta, esqueci a senha, assinatura)

Fluxo: `agenteassume.com.br` → botão Entrar → `app.agenteassume.com.br/entrar` → **Criar conta** → `/assinar` (Mercado Pago, mensalidade no cartão) → painel. Depois do pagamento vocês recebem um aviso para criar a instância Z-API da clínica; ela lê o QR Code em `/painel/whatsapp`.

| Variável | Para quê |
|----------|----------|
| `CLINICA_MP_ACCESS_TOKEN` | Access Token do Mercado Pago (se vazio, usa `MP_ACCESS_TOKEN`) |
| `EMAIL_FROM` | Remetente (padrão `nao-responda@agenteassume.com.br`) |
| `RESEND_API_KEY` ou `BREVO_API_KEY` | Envio de e-mail por API (o plano Hobby do Railway bloqueia SMTP) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` | Envio por SMTP (só no plano Pro do Railway) |
| `AVISO_EMAIL`, `AVISO_WHATSAPP` | Onde vocês recebem "clínica nova pagou" |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Todos os avisos da equipe também no Telegram (queda do WhatsApp de clínica a cada 5 min, limite, etc.). Não depende do nosso WhatsApp |
| `CLINICA_EXPERIMENTAR_LIMITE` | Mensagens por dia na aba Experimentar do painel (padrão 60; o admin muda por clínica) |
| `ZAPI_PARTNER_TOKEN` | Token de parceiro (integrador) da Z-API. Com ele, a instância da clínica é criada e assinada sozinha depois do pagamento. Usa o `ZAPI_CLIENT_TOKEN` da conta. |

### Do WhatsApp até conectar (entrar com código, Pix/cartão, Evolution)

1. **Conversa no WhatsApp** com o número de vendas. No prompt do agente, `[LINK_CONTRATAR]` vira
   `{APP_URL}/entrar?tel=<número do lead>` (`APP_URL`, se vazio, usa `BASE_URL`).
2. **Entrar com código:** em `/entrar` a pessoa digita o celular e recebe um código de 6 números pelo número de vendas.
   Só recebe código quem já conversou com a gente (`historico:<tel>`) ou já tem conta. Se não tem conta, ela nasce
   com o que a captação guardou (nome da clínica, cidade, endereço, horário) e abre `/primeiro-acesso` para conferir.
   Contas antigas de e-mail também entram pelo WhatsApp de avisos da clínica.
3. **Pagar com Pix ou cartão** (`/assinar` → `/pagar`, Checkout Pro, sem boleto). Cada pagamento aprovado libera
   N dias (padrão 30). O primeiro pode ter taxa de instalação. O aviso do Mercado Pago (`/webhook/mercadopago`) ou a
   volta do pagamento liberam sozinhos. A assinatura com débito automático continua como opção quando não há instalação.
4. **Ao pagar:** cria a instância `aga-<slug>` na Evolution com o webhook da clínica, marca o funil como "Pagou" e manda
   pelo WhatsApp o link para conectar.
5. **Conectar** em `/painel/whatsapp`: **pelo celular** (código de 8 caracteres digitado em Dispositivos conectados →
   Conectar com número de telefone) ou **com QR Code**. A página percebe sozinha quando conectou.

Medição: `/admin/clinicas` mostra quantas clínicas entraram pelo WhatsApp, pagaram e conectaram.

| Variável | Para quê |
|----------|----------|
| `EVOLUTION_URL`, `EVOLUTION_API_KEY` | Servidor da Evolution (o mesmo do número de vendas). Com elas, o número de quem paga nasce na Evolution |
| `CLINICA_PROVEDOR` | `evolution` ou `zapi` para forçar onde criar o número (padrão: Evolution se configurada) |
| `WHATSAPP_VENDAS` | Número de vendas para o link "Chamar no WhatsApp" (padrão 5551974005236) |
| `APP_URL` | Endereço do painel para o `[LINK_CONTRATAR]` (ex.: https://app.agenteassume.com.br) |

O valor (mensalidade), a instalação e os dias por pagamento ficam em `/admin/clinicas` (card Plano).

O valor da mensalidade fica em `/admin/clinicas` (card Plano). No Mercado Pago, aponte o webhook de **Assinaturas** para `https://app.agenteassume.com.br/webhook/mercadopago`; mesmo sem ele, o painel confere a assinatura na volta do pagamento e a cada 12 horas.

---

## Testes da agenda e do assistente

Ficam em `tests/` e rodam sozinhos no GitHub a cada push e PR (aba **Actions → Testes da agenda e do assistente**).

- **Regras da agenda (sem IA, grátis):** dias e horários de cada profissional, duração, antecedência, janela de dias,
  conflitos, bloqueios, cancelar e remarcar, simulação, fuso de São Paulo, feriados nacionais, e o que as ferramentas
  devolvem ao assistente ("amanhã", "dia 25", "semana que vem", profissional inexistente, hora escrita "9h" etc.).
- **Conversas com a IA (pacientes simulados):** 12 cenários de paciente conversando com o assistente; cada consulta
  marcada é conferida contra a agenda e um juiz lê a conversa e aponta erros. Para rodar: cadastre o secret
  `ANTHROPIC_API_KEY` no repositório e, em Actions, clique em **Run workflow**. O relatório sai como arquivo
  `relatorio-conversas` na própria execução.

No computador: `pip install -r requirements.txt -r requirements-dev.txt && pytest` (conversas: `ANTHROPIC_API_KEY=... pytest -m ia -s`).
Para cobrir um bug novo, acrescente um cenário em `tests/test_conversas_ia.py` (lista `CENARIOS`) ou um teste em `tests/test_assistente_ferramentas.py`.
