from google.genai import types
from google import genai
import psycopg2  # Conector do PostgreSQL
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse
from flask import Flask, request, send_file, render_template_string, redirect, jsonify
import requests
from datetime import datetime
import re
import csv
import json
import os

# NOVA IMPORTAÇÃO OFICIAL DO GEMINI

app = Flask(__name__, static_folder='static', static_url_path='/static')

# Código base do Meta Pixel — VIO (vio.creariscoretech.com), ID 762413377585814
META_PIXEL_CODE = """
        <!-- Meta Pixel Code -->
        <script>
        !function(f,b,e,v,n,t,s)
        {if(f.fbq)return;n=f.fbq=function(){n.callMethod?
        n.callMethod.apply(n,arguments):n.queue.push(arguments)};
        if(!f._fbq)f._fbq=n;n.push=n;n.loaded=!0;n.version='2.0';
        n.queue=[];t=b.createElement(e);t.async=!0;
        t.src=v;s=b.getElementsByTagName(e)[0];
        s.parentNode.insertBefore(t,s)}(window, document,'script',
        'https://connect.facebook.net/en_US/fbevents.js');
        fbq('init', '762413377585814');
        fbq('track', 'PageView');
        </script>
        <noscript><img height="1" width="1" style="display:none"
        src="https://www.facebook.com/tr?id=762413377585814&ev=PageView&noscript=1"
        /></noscript>
        <!-- End Meta Pixel Code -->
"""

# Configurações Globais via Variáveis de Ambiente na Render
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
TWILIO_NUMBER = os.environ.get("TWILIO_NUMBER")
DATABASE_URL = os.environ.get("DATABASE_URL")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET")

# Inicializa o Twilio Client se as chaves existirem
twilio_client = None
if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
    twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

# Inicializa o cliente oficial do Gemini forçando a versão v1beta (Exigido para modo JSON)
ai_client = None
if GEMINI_API_KEY:
    ai_client = genai.Client(api_key=GEMINI_API_KEY, http_options={
                             'api_version': 'v1beta'})
    print("🚀 Nova API do Gemini configurada com sucesso!")
else:
    print("⚠️ AVISO: GEMINI_API_KEY não localizada.")


# ==========================================
#  FUNÇÕES DE SUPORTE AO BANCO DE DADOS
# ==========================================

def obter_conexao_banco():
    if not DATABASE_URL:
        return None
    try:
        uri = DATABASE_URL
        if uri.startswith("postgres://"):
            uri = uri.replace("postgres://", "postgresql://", 1)
        conn = psycopg2.connect(uri, connect_timeout=5)
        return conn
    except Exception as e:
        print(f"⚠️ Erro ao conectar ao banco-vio: {e}")
        return None


def verificar_e_registrar_usuario(id_whatsapp):
    id_limpo = str(id_whatsapp).replace("whatsapp:", "").strip()
    conn = obter_conexao_banco()
    if not conn:
        return False
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO usuarios (id_whatsapp, plano_ativo, data_validade) 
                       VALUES (%s, TRUE, CURRENT_TIMESTAMP + INTERVAL '7 days') 
                       ON CONFLICT (id_whatsapp) DO NOTHING;""",
                    (id_limpo,)
                )
        return True
    except Exception as e:
        print(f"❌ Erro ao registar utilizador no banco: {e}")
        return False
    finally:
        if conn:
            conn.close()


def verificar_assinatura_ativa(id_whatsapp):
    id_limpo = str(id_whatsapp).replace("whatsapp:", "").strip()
    conn = obter_conexao_banco()
    if not conn:
        return True
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT plano_ativo, data_validade FROM usuarios WHERE id_whatsapp = %s;", (id_limpo,))
            resultado = cursor.fetchone()

            if resultado:
                ativo, validade = resultado
                if not ativo or (validade and datetime.now() > validade):
                    return False
            return True
    except Exception as e:
        print(f"⚠️ Erro ao verificar assinatura: {e}")
        return True
    finally:
        if conn:
            conn.close()


def normalizar_numero_whatsapp(numero):
    if not numero:
        return ""
    limpo = str(numero).replace("whatsapp:", "").strip()
    apenas_digitos = re.sub(r"\D", "", limpo)
    return f"+{apenas_digitos}" if apenas_digitos else ""


# APENAS estes números têm acesso gratuito sem assinatura ativa no banco
NUMEROS_GRATIS_AUTORIZADOS = {
    normalizar_numero_whatsapp("+351931477038"),
    normalizar_numero_whatsapp("+351912957670"),
    # Paula Alexandra (se mantiver no plano gratuito)
    normalizar_numero_whatsapp("+351960410927"),
}


def tem_acesso_autorizado(id_whatsapp):
    num_norm = normalizar_numero_whatsapp(id_whatsapp)
    if not num_norm:
        return False

    # 1. Permite apenas números explicitamente liberados no plano gratuito
    if num_norm in NUMEROS_GRATIS_AUTORIZADOS:
        return True

    # 2. Caso contrário, exige assinatura ativa e válida no banco
    sem_mais = num_norm.lstrip("+")
    com_prefixo = f"whatsapp:{num_norm}"

    conn = obter_conexao_banco()
    if not conn:
        return False

    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT plano_ativo, data_validade
                FROM usuarios
                WHERE id_whatsapp IN (%s, %s, %s)
                ORDER BY data_validade DESC NULLS LAST
                LIMIT 1;
                """,
                (num_norm, sem_mais, com_prefixo),
            )
            resultado = cursor.fetchone()

        if not resultado:
            return False

        ativo, validade = resultado
        if not ativo:
            return False

        if validade is not None:
            agora = datetime.now(validade.tzinfo) if getattr(
                validade, "tzinfo", None) else datetime.now()
            if agora > validade:
                return False

        return True
    except Exception as e:
        print(f"⚠️ Erro ao validar acesso do utilizador {num_norm}: {e}")
        return False
    finally:
        conn.close()


def salvar_transacao_banco(id_whatsapp, tipo, valor, local, category, texto_puro, lista_itens=None):
    id_limpo = str(id_whatsapp).replace("whatsapp:", "").strip()
    # verificar_e_registrar_usuario(id_limpo)

    try:
        if isinstance(valor, str):
            valor = re.sub(r"[^\d.,]", "", valor)
            if "," in valor and "." in valor:
                valor = valor.replace(",", "")
            elif "," in valor:
                valor = valor.replace(",", ".")
        valor_numerico = float(valor) if valor else 0.0
    except (ValueError, TypeError):
        print(
            f"⚠️ Aviso: Valor '{valor}' inválido recebido. Convertido para 0.0.")
        valor_numerico = 0.0

    conn = obter_conexao_banco()
    if not conn:
        return False
    try:
        with conn:
            with conn.cursor() as cursor:
                # 🛠️ CORREÇÃO: Cria a coluna texto_puro se ela ainda não existir na tabela
                cursor.execute(
                    "ALTER TABLE transacoes ADD COLUMN IF NOT EXISTS texto_puro TEXT;")

                # Inserção principal retornando o ID gerado
                cursor.execute(
                    """INSERT INTO transacoes (id_whatsapp, tipo, valor, local, categoria, texto_puro)
                       VALUES (%s, %s, %s, %s, %s, %s) RETURNING id;""",
                    (id_limpo, tipo, valor_numerico, local, category, texto_puro)
                )
                transacao_id = cursor.fetchone()[0]

                # Se houver itens detalhados extraídos pela IA, salva na tabela filha
                if lista_itens and isinstance(lista_itens, list):
                    for item in lista_itens:
                        try:
                            orig = item.get("original", "Item desconhecido")
                            trad = item.get("traduzido", orig)
                            qtd = int(item.get("qtd", 1))
                            p_un = float(item.get("preco_un", 0.0))
                            p_tot = float(item.get("total", p_un * qtd))

                            cursor.execute(
                                """INSERT INTO itens_transacao (transacao_id, nome_original, nome_traduzido, quantidade, preco_unitario, preco_total)
                                   VALUES (%s, %s, %s, %s, %s, %s);""",
                                (transacao_id, orig, trad, qtd, p_un, p_tot)
                            )
                        except Exception as e_item:
                            print(
                                f"⚠️ Erro ao inserir item individual da compra: {e_item}")

        print("💾 Transação completa e itens gravados com sucesso no PostgreSQL!")
        return True
    except Exception as e:
        print(f"❌ Erro ao inserir transação no PostgreSQL: {e}")
        return False
    finally:
        if conn:
            conn.close()


def apagar_ultima_transacao(id_whatsapp):
    """Procura e elimina a última transação inserida pelo usuário"""
    conexao = obter_conexao_banco()  # use a sua função existente de conexão
    if not conexao:
        return False

    try:
        with conexao.cursor() as cur:
            # Seleciona o ID da última transação desse usuário usando o ID sequencial ou data
            cur.execute(
                "SELECT id FROM transacoes WHERE id_whatsapp = %s ORDER BY id DESC LIMIT 1;",
                (id_whatsapp,)
            )
            resultado = cur.fetchone()

            if resultado:
                id_transacao = resultado[0]
                # Elimina a transação específica
                cur.execute("DELETE FROM transacoes WHERE id = %s;",
                            (id_transacao,))
                conexao.commit()
                return True
            return False
    except Exception as e:
        print(f"❌ Erro ao apagar última transação: {e}")
        return False
    finally:
        conexao.close()

# ==========================================
#  FUNÇÕES DO CORE E INTELIGÊNCIA ARTIFICIAL
# ==========================================


def obter_arquivo_usuario(id_usuario):
    csv_usuario = f"/tmp/financeiro_{id_usuario}.csv"
    if not os.path.exists(csv_usuario):
        with open(csv_usuario, "w", encoding="utf-8") as f:
            f.write("Data,Tipo,Valor,Local/Origem,Categoria\n")
    return csv_usuario


def verificar_se_e_comando_resumo(texto):
    if not texto:
        return False

    palavra_limpa = texto.strip().lower()
    if palavra_limpa in ["resumo", "relatorio", "relatório", "contador", "summary"]:
        return True

    if not ai_client:
        return False

    prompt = (
        "Atue como um classificador de intenção linguística de alta precisão de nível global.\n"
        "Analise a mensagem enviada pelo usuário in qualquer idioma e determine se ele está solicitando um resumo, relatório, extrato ou balanço de finanças.\n"
        "Se for um lançamento de despesa comum ou uma notificação bancária recebida, responda obrigatoriamente false.\n\n"
        f"Mensagem do usuário: \"{texto}\"\n\n"
        "Responda estritamente com um JSON no seguinte formato:\n"
        "{\n"
        '  "e_resumo": true ou false\n'
        "}"
    )
    try:
        resposta = ai_client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            ),
        )
        texto_limpo = resposta.text.strip().replace(
            "```json", "").replace("```", "").strip()
        dados = json.loads(texto_limpo)
        return dados.get("e_resumo", False)
    except Exception as e:
        print(f"⚠️ Erro na classificação do comando: {e}")
        return False


def inteligencia_universal_gemini(texto_ou_transcricao):
    if not ai_client or not texto_ou_transcricao:
        return "Saída", "", "Desconhecido", "🛒 Outros Gastos", None, "pt"

    prompt = (
        "Atue como um analista financeiro multilíngue de altíssima precisão.\n"
        "Analise o texto fornecido pelo usuário (pode estar em português, espanhol, catalão, inglês, francês, russo, chinês, japonês, etc).\n"
        "Identifique e extraia os dados fundamentais da transação financeira.\n\n"
        "Regras cruciais:\n"
        "1. Identifique o tipo: 'Entrada' se for ganho/salário/reembolso, 'Saída' se for gasto/compra/pagamento.\n"
        "2. Identifique o valor numérico exato com ponto decimal.\n"
        "3. Limpe o nome do Estabelecimento comercial.\n"
        "4. Atribua uma categoria coerente acompanhada de um emoji adequado.\n"
        "5. Identifique o IDIOMA em que o usuário enviou a mensagem (ex: 'pt', 'es', 'en', 'fr', 'ru', 'zh', 'ja').\n\n"
        f"Texto para análise: \"{texto_ou_transcricao}\"\n\n"
        "Formatos JSON estrito exigido:\n"
        "{\n"
        '  "tipo": "Entrada" ou "Saída",\n'
        '  "valor": "9.55",\n'
        '  "local": "Nome limpo do estabelecimento",\n'
        '  "categoria": "Emoji + Categoria",\n'
        '  "idioma_usuario": "código do idioma detetado"\n'
        "}"
    )
    try:
        resposta = ai_client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            ),
        )
        texto_limpo = resposta.text.strip().replace(
            "```json", "").replace("```", "").strip()
        dados = json.loads(texto_limpo)

        return (
            dados.get("tipo", "Saída"),
            dados.get("valor", ""),
            dados.get("local", "Desconhecido"),
            dados.get("categoria", "🛒 Outros Gastos"),
            dados.get("idioma_usuario", "pt")
        )
    except Exception as e:
        print(f"❌ Erro na análise de texto do Gemini: {e}")
        valores = re.findall(r"\d+(?:[.,]\d+)?", texto_ou_transcricao)
        v = valores[0].replace(",", ".") if valores else ""
        return "Saída", v, "Não especificado", "🛒 Outros Gastos", "pt"


def processar_midia_url(url_midia, mime_type):
    if not ai_client:
        return {}

    # 1. Identificação do Tipo de Mídia e Extensão
    eh_audio = "audio" in mime_type
    eh_pdf = "pdf" in mime_type

    if eh_pdf:
        ext = "pdf"
    elif eh_audio:
        ext = "ogg"
    else:
        ext = "jpg"

    arquivo_temp = f"/tmp/temp_twilio_media.{ext}"

    try:
        resposta = requests.get(url_midia, auth=(
            TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN))
        with open(arquivo_temp, "wb") as f:
            f.write(resposta.content)

        midia_gemini = ai_client.files.upload(file=arquivo_temp)

        # 2. CASO SEJA ÁUDIO
        if eh_audio:
            prompt = "Transcreva este áudio com atenção aos valores e locais mencionados. Preserve a linguagem natural."
            resposta_gemini = ai_client.models.generate_content(
                model="gemini-3.8-flash",
                contents=[midia_gemini, prompt]
            )
            return {"texto_puro": resposta_gemini.text.strip()}

        # 3. CASO SEJA PDF OU IMAGEM
        else:
            # Prompt enriquecido para aceitar tanto Imagens quanto PDFs/Faturas
            prompt = (
                "Você é um leitor óptico (OCR) e analisador financeiro universal de última geração.\n"
                "Analise este documento/fatura/talão/recibo de qualquer lugar do mundo (Catalunha, Espanha, Rússia, Japão, etc).\n"
                "1. Extraia o valor TOTAL da compra/fatura e o nome limpo do estabelecimento/empresa.\n"
                "2. Extraia TODOS os produtos ou serviços listados.\n"
                "3. IMPORTANTE: Identifique o idioma do documento e TRADUZA o nome de cada item/serviço automaticamente para o idioma do usuário (ex: Catalão 'Bossa plastic' -> 'Saco Plástico').\n"
                "4. Identifique se é um gasto/saída ou receita/entrada (padrão é Saída, a menos que seja um comprovante de transferência/depósito recebido).\n"
                "5. Identifique o idioma de resposta adequado baseado no contexto do usuário.\n\n"
                "Retorne estritamente um objeto JSON estruturado como o modelo abaixo:\n"
                "{\n"
                '  "local": "Nome limpo do estabelecimento ou empresa",\n'
                '  "total": "Valor total numérico (ex: 5.45)",\n'
                '  "moeda": "EUR",\n'
                '  "categoria": "Emoji + Nome da Categoria Coerente",\n'
                '  "tipo": "Saída",\n'
                '  "idioma_usuario": "pt",\n'
                '  "itens": [\n'
                '     {"original": "NOME ORIGINAL", "traduzido": "NOME TRADUZIDO", "qtd": 1, "preco_un": 1.20, "total": 1.20}\n'
                '  ]\n'
                "}"
            )

            resposta_gemini = ai_client.models.generate_content(
                model="gemini-3.8-flash",
                contents=[midia_gemini, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                ),
            )
            texto_json = resposta_gemini.text.strip().replace(
                "```json", "").replace("```", "").strip()
            print(
                f"📸/📄 Resposta JSON Estruturada do Gemini para Mídia ({ext}): {texto_json}")
            return json.loads(texto_json)
        dados = json.loads(texto_json)

        if isinstance(dados, dict):
            itens_doc = dados.get("itens") or []
            texto_itens = " ".join(
                str(item.get("original") or item.get("traduzido") or item)
                if isinstance(item, dict)
                else str(item)
                for item in itens_doc
            )
            texto_doc = f"{dados.get('local') or ''} {dados.get('categoria') or ''} {texto_itens}".lower(
            )
            termos_salario = (
                "recibo de vencimento",
                "recibo de salário",
                "recibo de salario",
                "vencimento base",
                "subsídio de alimentação",
                "subsidio de alimentacao",
                "duodécimos",
                "duodecimos",
                "salário",
                "salario",
            )
            if dados.get("tipo") != "entrada" and any(t in texto_doc for t in termos_salario):
                dados["tipo"] = "entrada"

        return dados

    except Exception as e:
        print(f"❌ Erro ao processar mídia: {e}")
        return {}
    finally:
        try:
            if 'midia_gemini' in locals():
                ai_client.files.delete(name=midia_gemini.name)
        except Exception:
            pass
        if os.path.exists(arquivo_temp):
            os.remove(arquivo_temp)


def traduzir_resposta_vios(mensagem_base, idioma_destino):
    """Garante que as mensagens do Vio cheguem no idioma nativo do utilizador"""
    if not ai_client or idioma_destino == "pt":
        return mensagem_base

    prompt = f"Traduza a seguinte mensagem do sistema financeiro para o idioma correspondente ao código '{idioma_destino}'. Mantenha a formatação Markdown e os Emojis intocados:\n\n{mensagem_base}"
    try:
        res = ai_client.models.generate_content(
            model="gemini-3.8-flash", contents=prompt)
        return res.text.strip()
    except Exception:
        return mensagem_base

# ==========================================
#  ROTA: GERADOR E DOWNLOAD DE EXCEL/CSV
# ==========================================


@app.route("/download/<id_usuario>", methods=["GET"])
def download_relatorio(id_usuario):
    csv_path = f"/tmp/extrato_{id_usuario}.csv"
    conn = obter_conexao_banco()
    if conn:
        try:
            # Força o commit automático para garantir alterações de DDL
            conn.autocommit = True

            id_com_mais = "+" + \
                id_usuario if not id_usuario.startswith("+") else id_usuario
            id_sem_mais = id_usuario.replace("+", "")

            with conn.cursor() as cursor:
                # 1. Garante que a coluna data_transacao existe no PostgreSQL
                cursor.execute(
                    "ALTER TABLE transacoes ADD COLUMN IF NOT EXISTS data_transacao TIMESTAMP DEFAULT NOW();")

                # 2. Busca os dados para o relatório
                cursor.execute("""
                    SELECT data_transacao, tipo, valor, local, categoria 
                    FROM transacoes 
                    WHERE id_whatsapp = %s OR id_whatsapp = %s
                    ORDER BY data_transacao DESC;
                """, (id_com_mais, id_sem_mais))
                linhas = cursor.fetchall()

            import csv
            from datetime import datetime

            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f, delimiter=";")
                writer.writerow(["Data", "Tipo", "Valor (€)",
                                "Local/Estabelecimento", "Categoria"])
                for row in linhas:
                    data_val = row[0]
                    if isinstance(data_val, datetime):
                        data_formatada = data_val.strftime("%d/%m/%Y %H:%M")
                    elif data_val is not None:
                        data_formatada = str(data_val)
                    else:
                        data_formatada = "-"

                    valor_val = row[2] if row[2] is not None else 0.0
                    writer.writerow(
                        [data_formatada, row[1], f"{valor_val:.2f}", row[3], row[4]])

            return send_file(csv_path, mimetype="text/csv", as_attachment=True, download_name=f"Vio_Extrato_{id_usuario}.csv")
        except Exception as e:
            return f"Erro ao gerar arquivo: {e}", 500
        finally:
            conn.close()
    return "Banco offline", 500

# ==========================================
#  ROTA: LANDING PAGE OFICIAL DO VIO
# ==========================================


LINK_STRIPE_SEMESTRAL = "https://buy.stripe.com/eVqdR9djG2Zt5W5dkm1Nu02"
LINK_STRIPE_ANUAL = "https://buy.stripe.com/8x23cv7ZmarVesBgwy1Nu01"


@app.route("/")
def index():
    html_landing_page = f"""
    <!DOCTYPE html>
    <html lang="pt">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Vio - O Seu Gestor Financeiro por Voz</title>
        <script src="https://cdn.tailwindcss.com"></script>
        {META_PIXEL_CODE}
    </head>
    <body class="bg-[#040814] text-white font-sans antialiased selection:bg-blue-500 selection:text-white">
        <header class="max-w-6xl mx-auto px-6 py-6 flex justify-between items-center border-b border-gray-900">
            <div class="flex items-center space-x-3">
                <span class="text-2xl font-black tracking-wider bg-gradient-to-r from-blue-400 to-indigo-500 bg-clip-text text-transparent">VIO</span>
            </div>
            <a href="#precos" class="bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white font-medium px-6 py-2.5 rounded-full transition duration-300 text-sm shadow-md shadow-blue-600/10">
                Aceder ao WhatsApp
            </a>
        </header>

        <section class="max-w-5xl mx-auto px-6 pt-16 pb-12 text-center">
            <div class="flex justify-center mb-8">
                <img src="https://github.com/terciomoreira/vio-app/blob/main/static/logo-vio.jpeg.jpeg?raw=true" alt="Logo Vio" class="w-40 h-auto rounded-2xl shadow-xl shadow-blue-500/5 border border-gray-800">
            </div>

            <h1 class="text-4xl md:text-6xl font-black tracking-tight leading-none bg-gradient-to-r from-white via-blue-100 to-blue-400 bg-clip-text text-transparent">
                O Seu Gestor Financeiro<br class="hidden md:block"> por Voz
            </h1>
            <p class="mt-6 text-lg md:text-xl text-gray-400 max-w-2xl mx-auto font-normal leading-relaxed">
                Controla todas as tuas despesas e ganhos enviando apenas mensagens de áudio ou texto no WhatsApp. Inteligência artificial pura, sem complicações.
            </p>
            <div class="mt-10 flex flex-wrap justify-center gap-4">
                <a href="#precos" class="inline-block bg-blue-600 hover:bg-blue-500 text-white font-bold px-8 py-4 rounded-xl text-lg transition duration-200 shadow-xl shadow-blue-600/20 transform hover:-translate-y-0.5">
                    Ver Planos e Preços
                </a>
                <a href="#como-funciona" class="inline-block bg-[#090f24] hover:bg-[#0e1736] border border-gray-700 text-gray-200 font-semibold px-7 py-4 rounded-xl text-lg transition duration-200">
                    Como Funciona
                </a>
            </div>
        </section>

        <!-- SECÇÃO: INSTRUÇÕES DETALHADAS DE USO -->
        <section id="como-funciona" class="max-w-4xl mx-auto px-6 py-12">
            <div class="text-center mb-10">
                <h2 class="text-2xl md:text-3xl font-extrabold tracking-tight bg-gradient-to-r from-white to-gray-400 bg-clip-text text-transparent">
                    Como funciona? É incrivelmente simples
                </h2>
                <p class="text-gray-400 mt-2 text-sm md:text-base">Esquece planilhas chatas e apps complexos. Fala com o Vio como falas com um amigo.</p>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-6">
                <div class="bg-[#080d1f] border border-gray-800 rounded-2xl p-6 hover:border-blue-500/30 transition duration-300">
                    <div class="flex items-center space-x-3 mb-3">
                        <span class="text-2xl">🎙️</span>
                        <h4 class="font-bold text-white tracking-wide">Por Voz ou Texto</h4>
                    </div>
                    <p class="text-gray-400 text-sm leading-relaxed">
                        Envia um áudio natural ou mensagem de texto no WhatsApp dizendo o que ganhaste ou gastaste. <br>
                        <span class="text-blue-400 font-medium italic mt-1 block">Ex: "Recebi 1500€ de salário hoje" ou "Paguei 12.50€ no almoço".</span>
                    </p>
                </div>

                <div class="bg-[#080d1f] border border-gray-800 rounded-2xl p-6 hover:border-blue-500/30 transition duration-300">
                    <div class="flex items-center space-x-3 mb-3">
                        <span class="text-2xl">📸</span>
                        <h4 class="font-bold text-white tracking-wide">Fotos de Faturas e Recibos</h4>
                    </div>
                    <p class="text-gray-400 text-sm leading-relaxed">
                        Tira uma foto de qualquer talão de compra. O Vio faz a leitura inteligente completa (OCR), extrai o total, categoriza e lista detalhadamente os produtos no banco.
                    </p>
                </div>

                <div class="bg-[#080d1f] border border-gray-800 rounded-2xl p-6 hover:border-blue-500/30 transition duration-300">
                    <div class="flex items-center space-x-3 mb-3">
                        <span class="text-2xl">📊</span>
                        <h4 class="font-bold text-white tracking-wide">Comandos de Resumo Instantâneo</h4>
                    </div>
                    <p class="text-gray-400 text-sm leading-relaxed">
                        Escreve ou diz a palavra <span class="text-indigo-400 font-semibold">"Resumo"</span> para receber um balanço. Podes refinar por tempo adicionando <span class="text-indigo-400 italic">"Semana", "Trimestre" ou "Ano"</span>.
                    </p>
                </div>

                <div class="bg-[#080d1f] border border-gray-800 rounded-2xl p-6 hover:border-blue-500/30 transition duration-300">
                    <div class="flex items-center space-x-3 mb-3">
                        <span class="text-2xl">🌍</span>
                        <h4 class="font-bold text-white tracking-wide">Suporte Multilíngue Inteligente</h4>
                    </div>
                    <p class="text-gray-400 text-sm leading-relaxed">
                        O Vio deteta o idioma da mensagem ou do talão automaticamente (seja Inglês, Espanhol, Catalão ou Russo), processa e responde-te sempre na tua língua nativa.
                    </p>
                </div>
            </div>
        </section>

        <!-- DESTAQUES RÁPIDOS -->
        <section class="max-w-4xl mx-auto px-6 py-4">
            <div class="bg-[#090f24] rounded-2xl border border-gray-800/60 p-8 shadow-2xl relative overflow-hidden group">
                <div class="absolute top-0 left-0 w-full h-[2px] bg-gradient-to-r from-transparent via-blue-500 to-transparent"></div>
                <div class="grid grid-cols-1 md:grid-cols-3 gap-8 text-center relative z-10">
                    <div class="flex flex-col items-center p-4">
                        <div class="w-12 h-12 bg-blue-500/10 rounded-full flex items-center justify-center text-blue-400 mb-4 text-xl">🎙️</div>
                        <h3 class="font-bold text-lg text-white tracking-wide">REGISTO DIRETO</h3>
                        <p class="text-sm text-gray-400 mt-2 italic">"Gastei 50 euros no Pingo Doce"</p>
                    </div>
                    <div class="flex flex-col items-center p-4 border-y md:border-y-0 md:border-x border-gray-800/80">
                        <div class="w-12 h-12 bg-indigo-500/10 rounded-full flex items-center justify-center text-indigo-400 mb-4 text-xl">📋</div>
                        <h3 class="font-bold text-lg text-white tracking-wide">CATEGORIZAÇÃO</h3>
                        <p class="text-sm text-gray-400 mt-2">Separação automática para o e-fatura</p>
                    </div>
                    <div class="flex flex-col items-center p-4">
                        <div class="w-12 h-12 bg-cyan-500/10 rounded-full flex items-center justify-center text-cyan-400 mb-4 text-xl">📊</div>
                        <h3 class="font-bold text-lg text-white tracking-wide">EXPORTAÇÃO</h3>
                        <p class="text-sm text-gray-400 mt-2">Relatórios prontos para o seu IRS / Contador</p>
                    </div>
                </div>
            </div>
        </section>

        <!-- PLANOS E PREÇOS -->
        <section id="precos" class="max-w-4xl mx-auto px-6 py-20 text-center">
            <div class="mb-12">
                <h2 class="text-2xl md:text-3xl font-extrabold tracking-tight bg-gradient-to-r from-white to-gray-400 bg-clip-text text-transparent">
                    Planos e Preços Vio
                </h2>
                <p class="text-gray-400 mt-2 text-sm md:text-base">Escolha a modalidade ideal para o seu ritmo. Cancelamento simples a qualquer momento.</p>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-8 items-stretch max-w-3xl mx-auto">
                <!-- SEMESTRAL -->
                <div class="bg-[#090f24] border border-gray-800 rounded-3xl p-8 shadow-xl flex flex-col justify-between">
                    <div>
                        <span class="inline-block bg-indigo-500/15 text-indigo-300 border border-indigo-500/30 text-xs uppercase font-bold px-3 py-1 rounded-full tracking-wider">6 Meses</span>
                        <h3 class="text-xl font-bold text-gray-200 mt-4">Assinatura Semestral Vio</h3>
                        <div class="mt-6 flex justify-center items-baseline text-white">
                            <span class="text-4xl font-black tracking-tight">36,00€</span>
                            <span class="ml-2 text-sm text-gray-400 font-medium">/semestre + IVA</span>
                        </div>
                        <ul class="mt-8 space-y-4 text-sm text-gray-300 text-left border-t border-gray-800/60 pt-6">
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Lançamentos por áudio e texto ilimitados</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Inteligência Artificial Ativa</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Comando "resumo" com análise imediata</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Download direto do Excel consolidado</span>
                            </li>
                        </ul>
                    </div>
                    <div class="mt-8">
                        <a href="{LINK_STRIPE_SEMESTRAL}" target="_blank" rel="noopener noreferrer" class="block w-full bg-indigo-600 hover:bg-indigo-500 text-white font-bold py-3.5 px-4 rounded-xl transition duration-200 text-center shadow-lg shadow-indigo-600/10">
                            Assinar Semestral 💳
                        </a>
                    </div>
                </div>

                <!-- ANUAL PROMOCIONAL -->
                <div class="bg-[#090f24] border border-blue-500/40 rounded-3xl p-8 shadow-2xl relative flex flex-col justify-between ring-1 ring-blue-500/20">
                    <span class="absolute -top-3 left-1/2 transform -translate-x-1/2 bg-blue-600 text-xs uppercase font-extrabold px-3 py-1 rounded-full tracking-wider whitespace-nowrap">Valor Anual Promocional</span>
                    <div>
                        <h3 class="text-xl font-bold text-white mt-2">Assinatura Anual Vio</h3>
                        <div class="mt-6 flex justify-center items-baseline text-white">
                            <span class="text-4xl font-black tracking-tight">65,00€</span>
                            <span class="ml-2 text-sm text-blue-300 font-medium">/ano · IVA já incluso</span>
                        </div>
                        <ul class="mt-8 space-y-4 text-sm text-gray-300 text-left border-t border-gray-800/60 pt-6">
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Lançamentos por áudio e texto ilimitados</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Inteligência Artificial Ativa</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Comando "resumo" com análise imediata</span>
                            </li>
                            <li class="flex items-center space-x-3">
                                <span class="text-blue-400">✔</span> <span>Download direto do Excel consolidado</span>
                            </li>
                        </ul>
                    </div>
                    <div class="mt-8">
                        <a href="{LINK_STRIPE_ANUAL}" target="_blank" rel="noopener noreferrer" class="block w-full bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white font-bold py-3.5 px-4 rounded-xl transition duration-200 text-center shadow-lg shadow-blue-600/20">
                            Ativar Plano Anual 💳
                        </a>
                    </div>
                </div>
            </div>

            <p class="text-xs text-gray-500 mt-8">Cancelamento fácil a qualquer momento. Processado via Stripe.</p>
        </section>

        <footer class="py-8 text-center text-xs text-gray-600 border-t border-gray-900 max-w-6xl mx-auto px-6">
            © 2026 Vio. Operando em conformidade com as diretrizes do ecossistema Twilio e Google Gemini AI Studio.
        </footer>
    </body>
    </html>
    """
    return html_landing_page


@app.route("/stripe-webhook", methods=["POST"])
def stripe_webhook():
    payload = request.data
    try:
        dados_evento = json.loads(payload)
        tipo_evento = dados_evento.get("type")

        print(f"💳 Webhook Stripe Recebido: {tipo_evento}")

        if tipo_evento in ("checkout.session.completed", "invoice.paid"):
            obj = dados_evento.get("data", {}).get("object", {})
            metadata = obj.get("metadata") or {}
            customer_details = obj.get("customer_details") or {}

            telefone_bruto = (
                metadata.get("id_whatsapp")
                or customer_details.get("phone")
                or obj.get("customer_phone")
                or ""
            )
            email_cliente = (
                customer_details.get("email")
                or obj.get("customer_email")
                or ""
            ).strip().lower()
            nome_cliente = (
                customer_details.get("name")
                or obj.get("customer_name")
                or ""
            ).strip()
            valor_total = obj.get("amount_total") or obj.get(
                "amount_paid") or 0

            if valor_total >= 6000:
                dias_validade = 365
            elif valor_total >= 3000:
                dias_validade = 180
            else:
                dias_validade = 35

            num_norm = normalizar_numero_whatsapp(telefone_bruto)
            conn = obter_conexao_banco()

            if conn:
                try:
                    with conn:
                        with conn.cursor() as cursor:
                            cursor.execute("""
                                ALTER TABLE usuarios
                                ADD COLUMN IF NOT EXISTS origem VARCHAR(50) DEFAULT 'organico',
                                ADD COLUMN IF NOT EXISTS email VARCHAR(255),
                                ADD COLUMN IF NOT EXISTS nome VARCHAR(255);
                            """)

                            if num_norm:
                                sem_mais = num_norm.lstrip("+")
                                com_prefixo = f"whatsapp:{num_norm}"

                                cursor.execute("""
                                    UPDATE usuarios
                                    SET plano_ativo = TRUE,
                                        data_validade = GREATEST(COALESCE(data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL,
                                        email = COALESCE(NULLIF(%s, ''), email),
                                        nome = COALESCE(NULLIF(%s, ''), nome)
                                    WHERE id_whatsapp IN (%s, %s, %s);
                                """, (str(dias_validade), email_cliente, nome_cliente, num_norm, sem_mais, com_prefixo))

                                if cursor.rowcount == 0:
                                    cursor.execute("""
                                        INSERT INTO usuarios (id_whatsapp, nome, email, origem, plano_ativo, data_validade)
                                        VALUES (%s, %s, %s, 'stripe', TRUE, CURRENT_TIMESTAMP + (%s || ' days')::INTERVAL)
                                        ON CONFLICT (id_whatsapp) DO UPDATE
                                        SET plano_ativo = TRUE,
                                            data_validade = GREATEST(COALESCE(usuarios.data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL,
                                            email = COALESCE(NULLIF(EXCLUDED.email, ''), usuarios.email),
                                            nome = COALESCE(NULLIF(EXCLUDED.nome, ''), usuarios.nome);
                                    """, (num_norm, nome_cliente, email_cliente, str(dias_validade), str(dias_validade)))

                                print(
                                    f"🚀 Cliente {num_norm} ({email_cliente}) ativado/renovado via Stripe por {dias_validade} dias!"
                                )
                            elif email_cliente:
                                cursor.execute("""
                                    UPDATE usuarios
                                    SET plano_ativo = TRUE,
                                        data_validade = GREATEST(COALESCE(data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL
                                    WHERE LOWER(email) = %s;
                                """, (str(dias_validade), email_cliente))
                                print(
                                    f"⚠️ Evento sem telefone, atualizado por e-mail {email_cliente} (linhas: {cursor.rowcount})"
                                )
                            else:
                                print(
                                    "⚠️ Evento Stripe sem telefone nem e-mail no payload.")
                except Exception as err:
                    print(
                        f"❌ Erro ao atualizar/inserir plano no banco via webhook: {err}")
                finally:
                    conn.close()

        return json.dumps({"success": True}), 200
    except Exception as e:
        print(f"❌ Falha crítica no processamento do webhook: {e}")
        return "Erro Interno", 400

# =========================================================
# WEBHOOK DO TWILIO (MECANISMO CENTRAL VIO)
# =========================================================


@app.route("/whatsapp", methods=["POST"])
def twilio_webhook():
    try:
        remetente = request.form.get("From", "")
        texto_recebido = request.form.get("Body", "")
        url_midia = request.form.get("MediaUrl0", "")
        mime_type = request.form.get("MediaContentType0", "").lower()

        # Identificação limpa do usuário
        id_usuario = remetente.replace("whatsapp:", "").strip()
        if not id_usuario:
            id_usuario = "desconhecido"

        if not tem_acesso_autorizado(id_usuario):
            print(
                f"⛔ Acesso bloqueado para o número não autorizado/sem assinatura: {id_usuario}")
            twiml_resp = MessagingResponse()
            twiml_resp.message(
                "🔒 *Vio:* Este número não está autorizado no plano gratuito nem possui uma assinatura ativa. "
                "Para ativar o seu acesso, fale com o administrador ou ative um plano em https://vio.creariscoretech.com/"
            )
            return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}

        # Inicialização inteligente de variáveis
        resultado_midia = None
        idioma_contexto = "pt"
        lista_itens_extraidos = []
        v = "0.00"
        simbolo = "€"
        l = "Desconhecido"
        c = "🛒 Outros Gastos"
        tipo = "Saída"

        # ---------------------------------------------------------
        # SE FOR ÁUDIO, TRATAMOS COMO TRANSCRIÇÃO DE TEXTO
        # ---------------------------------------------------------
        if url_midia and ("audio" in mime_type or "ogg" in mime_type or "amr" in mime_type):
            try:
                # Processa o áudio através da função existente de mídia/áudio
                resultado_audio = processar_midia_url(url_midia, mime_type)
                if isinstance(resultado_audio, dict):
                    texto_recebido = resultado_audio.get("texto_puro", "")
                else:
                    texto_recebido = str(resultado_audio)
                url_midia = ""  # Limpa para não cair no fluxo de recibo/foto
            except Exception as e_audio:
                print(f"⚠️ Erro ao processar áudio: {e_audio}")
                texto_recebido = "Erro ao transcrever áudio"

        # ---------------------------------------------------------
        # 1. PRIORIDADE: FOTO / RECIBO / DOCUMENTO COM TOTAL
        # ---------------------------------------------------------
        if url_midia:
            try:
                resultado_midia = processar_midia_url(url_midia, mime_type)
            except Exception as e_gemini:
                print(f"⚠️ Erro na API do Gemini para mídia: {e_gemini}")
                twiml_resp = MessagingResponse()
                twiml_resp.message(
                    "⚠️ *Vio:* Os servidores de IA estão ocupados. Tenta enviar a foto novamente em instantes.")
                return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}

            if isinstance(resultado_midia, dict):
                simbolo = resultado_midia.get(
                    "simbolo_moeda") or resultado_midia.get("moeda") or "€"
                idioma_contexto = resultado_midia.get("idioma_usuario", "pt")
                tipo = resultado_midia.get("tipo", "Saída")

                if "total" in resultado_midia:
                    v_total = resultado_midia.get("total")
                    v_local = resultado_midia.get("local", "Desconhecido")
                    v_cat = resultado_midia.get("categoria", "🛒 Outros Gastos")
                    lista_itens_extraidos = resultado_midia.get("itens", [])

                    v = str(v_total)
                    l = str(v_local) if v_local else "Não especificado"
                    c = str(v_cat) if v_cat else "🛒 Outros Gastos"

                    # SALVA NO BANCO DE DADOS
                    salvar_transacao_banco(
                        id_whatsapp=id_usuario,
                        tipo=tipo,
                        valor=v,
                        local=l,
                        category=c,
                        texto_puro=f"Despesa de {v}{simbolo} no {l}",
                        lista_itens=lista_itens_extraidos
                    )

                  # MONTAGEM DA RESPOSTA DO RECIBO
                    resposta_texto = f"✅ *Vio:* Entendi! Despesa de *{v}{simbolo}* no *{l}* em *({c})*."

                    if lista_itens_extraidos:
                        resposta_texto += f"\n\n📦 *Produtos Detetados ({len(lista_itens_extraidos)}):*"
                        for it in lista_itens_extraidos[:6]:
                            nome_p = it.get('traduzido') or it.get(
                                'original') or 'Produto'
                            qtd_p = it.get('qtd', 1)
                            tot_p = it.get('total', '0.00')
                            resposta_texto += f"\n• {nome_p} ({qtd_p}x) -> {tot_p} {simbolo}"
                        if len(lista_itens_extraidos) > 6:
                            resposta_texto += f"\n_...e mais {len(lista_itens_extraidos) - 6} itens guardados no banco._"

                    resposta_final_traduzida = traduzir_resposta_vios(
                        resposta_texto, idioma_contexto)

                    # ENVIO ATIVO VIA API REST TWILIO (À PROVA DE TIMEOUT)
                    try:
                        twilio_account_sid = os.environ.get(
                            "TWILIO_ACCOUNT_SID")
                        twilio_auth_token = os.environ.get("TWILIO_AUTH_TOKEN")
                        if twilio_account_sid and twilio_auth_token:
                            client_twilio = Client(
                                twilio_account_sid, twilio_auth_token)
                            numero_bot = request.form.get(
                                "To", "whatsapp:+14155238886")
                            client_twilio.messages.create(
                                from_=numero_bot,
                                body=resposta_final_traduzida,
                                to=remetente
                            )
                            print(
                                f"📤 [API ATIVA TWILIO] Recibo enviado com sucesso para {remetente}")
                            return str(MessagingResponse()), 200, {'Content-Type': 'text/xml; charset=utf-8'}
                    except Exception as e_twilio_api:
                        print(
                            f"⚠️ Falha no envio ativo Twilio, usando fallback TwiML: {e_twilio_api}")

                    # Fallback TwiML caso ocorra algum contratempo com o cliente REST
                    twiml_resp = MessagingResponse()
                    twiml_resp.message(resposta_final_traduzida)
                    return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}
                else:
                    texto_recebido = resultado_midia.get("texto_puro", "")

        # ---------------------------------------------------------
        # 2. SEGUNDA PRIORIDADE: COMANDO DE RESUMO
        # ---------------------------------------------------------
        if texto_recebido and verificar_se_e_comando_resumo(texto_recebido):
            mensagem_min = texto_recebido.lower()
            query_filtro = "data_transacao >= DATE_TRUNC('month', NOW())"
            periodo_texto = "deste mês"

            if "semana" in mensagem_min:
                query_filtro = "data_transacao >= NOW() - INTERVAL '7 days'"
                periodo_texto = "dos últimos 7 dias"
            elif "trimestre" in mensagem_min:
                query_filtro = "data_transacao >= NOW() - INTERVAL '3 months'"
                periodo_texto = "dos últimos 3 meses"
            elif "ano" in mensagem_min or "anual" in mensagem_min:
                query_filtro = "data_transacao >= NOW() - INTERVAL '1 year'"
                periodo_texto = "deste último ano"
            elif "5 anos" in mensagem_min:
                query_filtro = "data_transacao >= NOW() - INTERVAL '5 years'"
                periodo_texto = "dos últimos 5 anos"

            conn = obter_conexao_banco()
            if conn:
                try:
                    id_com_mais = "+" + \
                        id_usuario if not id_usuario.startswith(
                            "+") else id_usuario
                    id_sem_mais = id_usuario.replace("+", "")

                    with conn.cursor() as cursor:
                        cursor.execute(
                            "ALTER TABLE transacoes ADD COLUMN IF NOT EXISTS data_transacao TIMESTAMP DEFAULT NOW();")
                        cursor.execute(f"""
                            SELECT categoria, SUM(valor) 
                            FROM transacoes 
                            WHERE tipo = 'Saída' AND (id_whatsapp = %s OR id_whatsapp = %s) AND {query_filtro}
                            GROUP BY categoria 
                            ORDER BY SUM(valor) DESC;
                        """, (id_com_mais, id_sem_mais))
                        linhas = cursor.fetchall()

                    twiml_resp = MessagingResponse()
                    msg = twiml_resp.message()

                    if linhas:
                        resposta_texto = f"📊 *Vio: Aqui está o teu Resumo Financeiro {periodo_texto}!*\n\n"
                        total_geral = 0
                        for cat, val in linhas:
                            categoria_nome = cat if cat else "🛒 Outros Gastos"
                            resposta_texto += f"• {categoria_nome}: *{val:.2f} €*\n"
                            total_geral += val
                        resposta_texto += f"\n💰 *Total acumulado de Saídas:* *{total_geral:.2f} €*"

                        host_app = request.host_url.rstrip('/')
                        link_download = f"{host_app}/download/{id_usuario}"
                        resposta_texto += f"\n\n📥 *Descarrega o Excel consolidado:* {link_download}"

                        msg.body(traduzir_resposta_vios(
                            resposta_texto, idioma_contexto))
                    else:
                        resposta_texto = f"📊 *Vio:* Não encontrei nenhuma despesa registada {periodo_texto}."
                        msg.body(traduzir_resposta_vios(
                            resposta_texto, idioma_contexto))

                    return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}
                except Exception as e_banco:
                    twiml_resp = MessagingResponse()
                    twiml_resp.message(
                        f"⚠️ *Vio:* Erro ao processar resumo: {e_banco}")
                    return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}
                finally:
                    conn.close()

        # ---------------------------------------------------------
        # 3. TERCEIRA PRIORIDADE: TEXTO COMUM OU ÁUDIO TRANSCRITO
        # ---------------------------------------------------------
        if texto_recebido:
            try:
                tipo, v, l, c, idioma_contexto = inteligencia_universal_gemini(
                    texto_recebido)
            except Exception:
                tipo, v, l, c, idioma_contexto = "Saída", "0.00", "Não especificado", "🛒 Outros Gastos", "pt"

            if v and str(v) != "0.00":
                salvar_transacao_banco(
                    id_whatsapp=id_usuario, tipo=tipo, valor=v, local=l, category=c, texto_puro=texto_recebido, lista_itens=[]
                )
                if tipo == "Entrada":
                    resposta_texto = f"💰 *Vio:* Entendi: *\"{texto_recebido}\"* -> Entrada de *{v}{simbolo}* em *({c})*."
                else:
                    resposta_texto = f"✅ *Vio:* Entendi: *\"{texto_recebido}\"* -> Despesa de *{v}{simbolo}* no *{l}* em *({c})*."
            else:
                resposta_texto = f"💬 *Vio:* Recebi a tua mensagem: \"{texto_recebido}\"."

            twiml_resp = MessagingResponse()
            twiml_resp.message(traduzir_resposta_vios(
                resposta_texto, idioma_contexto))
            return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}

        # Resposta padrão caso receba algo vazio
        twiml_resp = MessagingResponse()
        twiml_resp.message(
            "👋 Olá! Envia-me uma foto de um recibo, um áudio ou escreve a tua despesa.")
        return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}

    except Exception as e_geral:
        print(f"❌ ERRO GRAVE NA ROTA WHATSAPP: {e_geral}")
        import traceback
        traceback.print_exc()
        twiml_resp = MessagingResponse()
        twiml_resp.message(
            f"⚠️ *Vio:* Ocorreu um erro ao processar a tua solicitação.")
        return str(twiml_resp), 200, {'Content-Type': 'text/xml; charset=utf-8'}


@app.route("/ativar-admin")
def ativar_admin():

    try:
        import psycopg2
        conn = psycopg2.connect(os.environ.get('DATABASE_URL'))
        cursor = conn.cursor()

        # Atualiza com as colunas reais descobertas
        cursor.execute("""
            UPDATE usuarios 
            SET plano_ativo = TRUE,
                data_validade = NOW() + INTERVAL '365 days'
            WHERE id_whatsapp LIKE '%351931477038%' 
               OR id_whatsapp LIKE '%351912957670%'
               OR id_whatsapp LIKE '%351960410927%';
        """)

        conn.commit()
        cursor.close()
        conn.close()
        return "<h1>✅ Contas VIP ativadas com sucesso por 1 ano!</h1><p>Já podem usar o WhatsApp normalmente.</p>"
    except Exception as e:
        return f"<h1>Erro ao ativar:</h1><p>{str(e)}</p>"


@app.route("/ativar-cliente/<numero>/<int:dias>")
def ativar_cliente_manual(numero, dias):
    num_norm = normalizar_numero_whatsapp(numero)
    if not num_norm:
        return "Número inválido", 400
    conn = obter_conexao_banco()
    if not conn:
        return "Banco offline", 500
    try:
        sem_mais = num_norm.lstrip("+")
        com_prefixo = f"whatsapp:{num_norm}"
        with conn:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE usuarios
                    SET plano_ativo = TRUE,
                        data_validade = CURRENT_TIMESTAMP + (%s || ' days')::INTERVAL,
                        origem = COALESCE(origem, 'stripe_manual')
                    WHERE id_whatsapp IN (%s, %s, %s);
                """, (str(dias), num_norm, sem_mais, com_prefixo))
                if cursor.rowcount == 0:
                    cursor.execute("""
                        INSERT INTO usuarios (id_whatsapp, origem, plano_ativo, data_validade)
                        VALUES (%s, 'stripe_manual', TRUE, CURRENT_TIMESTAMP + (%s || ' days')::INTERVAL);
                    """, (num_norm, str(dias)))
        return f"<h1>✅ Cliente {num_norm} ativado por {dias} dias!</h1>", 200
    except Exception as e:
        return f"<h1>Erro:</h1><p>{e}</p>", 500
    finally:
        conn.close()


# ==========================================
#  ROTA DE SUCESSO STRIPE (PÓS-PAGAMENTO)
# ==========================================


@app.route('/sucesso')
def sucesso():
    whatsapp_url = "https://wa.me/17543244066?text=Olá!%20Acabei%20de%20ativar%20minha%20conta."
    return f'''
    <!DOCTYPE html>
    <html lang="pt">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Bem-vindo ao Vio Finance!</title>
        <script src="https://cdn.tailwindcss.com"></script>
        {META_PIXEL_CODE}
    </head>
    <body class="bg-slate-950 text-white min-h-screen flex items-center justify-center p-4 font-sans">
        <div class="max-w-md w-full bg-slate-900 border border-slate-800 rounded-2xl p-8 text-center shadow-2xl">
            <div class="text-5xl mb-4">🚀</div>
            <h1 class="text-2xl font-bold mb-2">Assinatura Confirmada!</h1>
            <p class="text-gray-400 text-sm mb-6">A tua conta no Vio Finance está ativa. Enviamos uma cópia das tuas credenciais para o teu e-mail.</p>
            
            <a href="{whatsapp_url}" target="_blank" class="block w-full bg-green-500 hover:bg-green-600 text-white font-bold py-3.5 px-6 rounded-xl transition duration-200 shadow-lg shadow-green-500/20 mb-4">
                💬 Iniciar no WhatsApp
            </a>

            <div class="mt-6 pt-6 border-t border-slate-800 text-xs text-gray-400 space-y-2">
                <p>Número Oficial do Vio: <br><span class="text-green-400 text-sm font-mono font-bold">+1 (754) 324-4066</span></p>
                <p class="text-gray-500 text-[11px]">Guarda este número nos teus contactos para facilitar os teus registos diários.</p>
            </div>
        </div>
    </body>
    </html>
    '''
# -------------------------------------------------------------
# PARCERIA PAULA ALEXANDRA CÍRCULO DE EXECELENCIA
# -------------------------------------------------------------


@app.route("/Circulodeexcelencia", methods=["GET", "POST"])
@app.route("/Circulodeexcelencia", methods=["GET", "POST"])
def parceria_Paula():
    if request.method == "POST":
        # Recebe os dados do formulário da landing page
        nome = request.form.get("nome")
        whatsapp_cliente = request.form.get(
            "whatsapp", "").strip().replace(" ", "").replace("+", "")
        email_cliente = request.form.get("email")

        try:
            conn = psycopg2.connect(os.environ.get('DATABASE_URL'))
            cursor = conn.cursor()

            # Salva ou atualiza o lead no PostgreSQL com a marcação 'Circulodeexcelencia'
            cursor.execute("""
                INSERT INTO usuarios (id_whatsapp, nome, email, origem, data_validade, plano_ativo)
                VALUES (%s, %s, %s, 'Circulodeexcelencia', NOW() + INTERVAL '7 days', TRUE)
                ON CONFLICT (id_whatsapp) DO UPDATE 
                SET origem = 'Circulodeexcelencia', 
                    data_validade = NOW() + INTERVAL '7 days',
                    plano_ativo = TRUE,
                    nome = EXCLUDED.nome,
                    email = EXCLUDED.email;
            """, (f"whatsapp:+{whatsapp_cliente}", nome, email_cliente))

            conn.commit()
            cursor.close()
            conn.close()

            # Redireciona diretamente para o link do Stripe fornecido
            return redirect("https://buy.stripe.com/8x23cv7ZmarVesBgwy1Nu01")

        except Exception as e:
            return f"Erro ao processar cadastro: {str(e)}", 500

    # Se for GET (Exibição da Landing Page)
    html_page = """
    <!DOCTYPE html>
    <html lang="pt">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Vio Finance x Paula Alexandra</title>
        <style>
            body { font-family: Arial, sans-serif; background-color: #0d1117; color: #fff; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
            .card { background: #161b22; padding: 2rem; border-radius: 12px; max-width: 400px; width: 90%; border: 1px solid #30363d; text-align: center; }
            h2 { color: #58a6ff; margin-bottom: 0.5rem; }
            p { color: #8b949e; font-size: 0.95rem; line-height: 1.4; }
            input { width: 100%; padding: 12px; margin: 8px 0; border-radius: 6px; border: 1px solid #30363d; background: #0d1117; color: #fff; box-sizing: border-box; }
            button { width: 100%; padding: 12px; background: #238636; color: white; border: none; border-radius: 6px; font-weight: bold; cursor: pointer; margin-top: 10px; font-size: 1rem; }
            button:hover { background: #2ea043; }
            .site-link { display: block; margin-top: 20px; color: #58a6ff; text-decoration: none; font-size: 0.85rem; }
            .site-link:hover { text-decoration: underline; }
        </style>
    </head>
    <body>
        <div class="card">
            <h2>🎁 Oferta Especial: Paula Alexandra</h2>
            <p>Garanta o seu acesso ao <strong>Vio Finance</strong> com condições exclusivas.</p>
            <form method="POST">
                <input type="text" name="nome" placeholder="Seu Nome" required>
                <input type="tel" name="whatsapp" placeholder="Seu WhatsApp (ex: 351912345678)" required>
                <input type="email" name="email" placeholder="Seu Melhor E-mail" required>
                <button type="submit">Quero Garantir a Oferta 🚀</button>
            </form>
            <a href="https://vio.creariscoretech.com/" target="_blank" class="site-link">Saiba mais sobre o Vio Finance</a>
        </div>
    </body>
    </html>
    """
    return render_template_string(html_page)


@app.route("/metricas-Paula")
def metricas_Paula():
    try:
        conn = psycopg2.connect(os.environ.get('DATABASE_URL'))
        cursor = conn.cursor()

        cursor.execute(
            "SELECT COUNT(*) FROM usuarios WHERE origem = 'Circulodeexcelencia';")
        total_leads = cursor.fetchone()[0]

        cursor.execute("""
            SELECT nome, id_whatsapp, email, data_validade 
            FROM usuarios 
            WHERE origem = 'Circulodeexcelencia' 
            ORDER BY data_validade DESC LIMIT 50;
        """)
        registros = cursor.fetchall()

        cursor.close()
        conn.close()

        linhas_tabela = "".join([
            f"<tr><td>{row[0] or 'Sem Nome'}</td><td>{row[1]}</td><td>{row[2] or '-'}</td></tr>"
            for row in registros
        ])

        html_dashboard = f"""
        <!DOCTYPE html>
        <html lang="pt">
        <head>
            <meta charset="UTF-8">
            <title>Métricas - Parceria Paula Alexandra</title>
            <style>
                body {{ font-family: Arial, sans-serif; background: #0d1117; color: #fff; padding: 20px; }}
                .box {{ background: #161b22; padding: 20px; border-radius: 8px; border: 1px solid #30363d; max-width: 800px; margin: 0 auto; }}
                h1 {{ color: #58a6ff; }}
                .metric {{ font-size: 2.5rem; font-weight: bold; color: #238636; margin: 10px 0; }}
                table {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}
                th, td {{ border: 1px solid #30363d; padding: 10px; text-align: left; }}
                th {{ background: #21262d; color: #58a6ff; }}
            </style>
        </head>
        <body>
            <div class="box">
                <h1>📊 Relatório de Leads: Paula Alexandra</h1>
                <p>Total de pessoas cadastradas até o momento:</p>
                <div class="metric">{total_leads} Leads</div>
                
                <h3>Últimos Cadastros</h3>
                <table>
                    <thead>
                        <tr>
                            <th>Nome</th>
                            <th>WhatsApp</th>
                            <th>E-mail</th>
                        </tr>
                    </thead>
                    <tbody>
                        {linhas_tabela if linhas_tabela else '<tr><td colspan="3">Nenhum cadastro registrado ainda.</td></tr>'}
                    </tbody>
                </table>
            </div>
        </body>
        </html>
        """
        return render_template_string(html_dashboard)

    except Exception as e:
        return f"Erro ao carregar métricas: {str(e)}", 500

    # -------------------------------------------------------------
# ROTA TEMPORÁRIA DE MIGRAÇÃO DO BANCO DE DADOS
# -------------------------------------------------------------


@app.route("/criar-colunas-db")
def criar_colunas_db():
    try:
        conn = psycopg2.connect(os.environ.get('DATABASE_URL'))
        cursor = conn.cursor()

        # Adiciona as colunas necessárias na tabela usuarios
        cursor.execute("""
            ALTER TABLE usuarios 
            ADD COLUMN IF NOT EXISTS origem VARCHAR(50) DEFAULT 'organico',
            ADD COLUMN IF NOT EXISTS email VARCHAR(255),
            ADD COLUMN IF NOT EXISTS nome VARCHAR(255);
        """)

        conn.commit()
        cursor.close()
        conn.close()
        return "<h1>✅ Colunas 'origem', 'email' e 'nome' criadas com sucesso no PostgreSQL!</h1>", 200
    except Exception as e:
        return f"<h1>Erro ao criar colunas:</h1><p>{str(e)}</p>", 500


@app.route("/status-cliente/<numero>")
def status_cliente(numero):
    num_norm = normalizar_numero_whatsapp(numero)
    if not num_norm:
        return "<h2>Número inválido</h2>", 400

    conn = obter_conexao_banco()
    if not conn:
        return "<h2>Banco offline</h2>", 500

    try:
        sem_mais = num_norm.lstrip("+")
        com_prefixo = f"whatsapp:{num_norm}"
        em_lista_gratis = num_norm in NUMEROS_GRATIS_AUTORIZADOS

        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id_whatsapp, plano_ativo, data_validade, origem, email, nome
                FROM usuarios
                WHERE id_whatsapp IN (%s, %s, %s)
                ORDER BY data_validade DESC NULLS LAST;
            """, (num_norm, sem_mais, com_prefixo))
            rows = cursor.fetchall()

        if not rows:
            return (
                f"<h2>Status do número {num_norm}</h2>"
                f"<p><b>Lista gratuita:</b> {'Sim' if em_lista_gratis else 'Não'}</p>"
                f"<p><b>Registo no banco:</b> Nenhum encontrado</p>"
            ), 200

        itens_html = []
        for id_w, ativo, validade, origem, email, nome in rows:
            itens_html.append(
                f"<li><b>ID:</b> {id_w} | <b>Ativo:</b> {ativo} | "
                f"<b>Validade:</b> {validade} | <b>Origem:</b> {origem or '-'} | "
                f"<b>Nome:</b> {nome or '-'} | <b>Email:</b> {email or '-'}</li>"
            )

        return (
            f"<h2>Status do número {num_norm}</h2>"
            f"<p><b>Lista gratuita:</b> {'Sim' if em_lista_gratis else 'Não'}</p>"
            f"<ul>{''.join(itens_html)}</ul>"
        ), 200
    except Exception as e:
        return f"<h2>Erro ao consultar status</h2><p>{e}</p>", 500
    finally:
        conn.close()


@app.route("/api/circulo-excelencia/sincronizar-assinatura", methods=["POST"])
def sincronizar_assinatura_circulo_excelencia():
    token_esperado = os.environ.get("CIRCULO_SYNC_TOKEN", "").strip()
    if token_esperado:
        token_recebido = request.headers.get("X-Circulo-Token", "").strip()
        if token_recebido != token_esperado:
            return jsonify({"ok": False, "error": "Não autorizado"}), 401

    dados = request.get_json(silent=True) or {}
    numero_bruto = dados.get("whatsapp") or dados.get("id_whatsapp") or ""
    email_cliente = (dados.get("email") or "").strip().lower()
    nome_cliente = (dados.get("nome") or "").strip()
    ativo = bool(dados.get("ativo", True))
    dias_renovacao = max(1, min(int(dados.get("dias", 35) or 35), 365))

    num_norm = normalizar_numero_whatsapp(numero_bruto)
    if not num_norm and not email_cliente:
        return jsonify({"ok": False, "error": "Informe whatsapp ou email"}), 400

    conn = obter_conexao_banco()
    if not conn:
        return jsonify({"ok": False, "error": "Banco indisponível"}), 500

    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute("""
                    ALTER TABLE usuarios
                    ADD COLUMN IF NOT EXISTS origem VARCHAR(50) DEFAULT 'organico',
                    ADD COLUMN IF NOT EXISTS email VARCHAR(255),
                    ADD COLUMN IF NOT EXISTS nome VARCHAR(255);
                """)

                if num_norm:
                    sem_mais = num_norm.lstrip("+")
                    com_prefixo = f"whatsapp:{num_norm}"

                    if ativo:
                        cursor.execute("""
                            UPDATE usuarios
                            SET plano_ativo = TRUE,
                                origem = COALESCE(NULLIF(origem, ''), 'circulo_excelencia'),
                                data_validade = GREATEST(COALESCE(data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL,
                                email = COALESCE(NULLIF(%s, ''), email),
                                nome = COALESCE(NULLIF(%s, ''), nome)
                            WHERE id_whatsapp IN (%s, %s, %s);
                        """, (str(dias_renovacao), email_cliente, nome_cliente, num_norm, sem_mais, com_prefixo))

                        if cursor.rowcount == 0:
                            cursor.execute("""
                                INSERT INTO usuarios (id_whatsapp, nome, email, origem, plano_ativo, data_validade)
                                VALUES (%s, %s, %s, 'circulo_excelencia', TRUE, CURRENT_TIMESTAMP + (%s || ' days')::INTERVAL)
                                ON CONFLICT (id_whatsapp) DO UPDATE
                                SET plano_ativo = TRUE,
                                    data_validade = GREATEST(COALESCE(usuarios.data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL,
                                    email = COALESCE(NULLIF(EXCLUDED.email, ''), usuarios.email),
                                    nome = COALESCE(NULLIF(EXCLUDED.nome, ''), usuarios.nome);
                            """, (num_norm, nome_cliente, email_cliente, str(dias_renovacao), str(dias_renovacao)))
                    else:
                        cursor.execute("""
                            UPDATE usuarios
                            SET plano_ativo = FALSE,
                                email = COALESCE(NULLIF(%s, ''), email),
                                nome = COALESCE(NULLIF(%s, ''), nome)
                            WHERE id_whatsapp IN (%s, %s, %s);
                        """, (email_cliente, nome_cliente, num_norm, sem_mais, com_prefixo))
                elif email_cliente:
                    if ativo:
                        cursor.execute("""
                            UPDATE usuarios
                            SET plano_ativo = TRUE,
                                data_validade = GREATEST(COALESCE(data_validade, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP) + (%s || ' days')::INTERVAL
                            WHERE LOWER(email) = %s;
                        """, (str(dias_renovacao), email_cliente))
                    else:
                        cursor.execute("""
                            UPDATE usuarios
                            SET plano_ativo = FALSE
                            WHERE LOWER(email) = %s;
                        """, (email_cliente,))

        return jsonify({
            "ok": True,
            "whatsapp": num_norm or None,
            "email": email_cliente or None,
            "ativo": ativo,
            "dias": dias_renovacao if ativo else 0
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()

CE_ALLOWED_ORIGINS = {
    "https://comunidadecirculodeexcelencia.com",
    "https://www.comunidadecirculodeexcelencia.com",
}


def _adicionar_headers_cors_ce(resp):
    origem = (request.headers.get("Origin") or "").strip()
    if origem in CE_ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origem
    else:
        resp.headers["Access-Control-Allow-Origin"] = "https://comunidadecirculodeexcelencia.com"

    resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Max-Age"] = "86400"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def garantir_tabela_ce_estado(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ce_platform_state (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    cursor.execute("""
        INSERT INTO ce_platform_state (id, payload)
        VALUES (1, '{}'::jsonb)
        ON CONFLICT (id) DO NOTHING;
    """)


@app.route("/api/ce/state", methods=["GET", "POST", "OPTIONS"])
def estado_ce():
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
        return _adicionar_headers_cors_ce(resp), 200

    conn = obter_conexao_banco()
    if not conn:
        resp = jsonify({"ok": False, "error": "Banco indisponível"})
        return _adicionar_headers_cors_ce(resp), 503

    try:
        if request.method == "GET":
            with conn:
                with conn.cursor() as cursor:
                    garantir_tabela_ce_estado(cursor)
                    cursor.execute("""
                        SELECT payload, EXTRACT(EPOCH FROM updated_at) AS updated_ts
                        FROM ce_platform_state
                        WHERE id = 1;
                    """)
                    row = cursor.fetchone()
                    payload = row[0] if row and isinstance(row[0], dict) else {}
                    updated_ts = float(row[1]) if row and row[1] is not None else 0.0

            resp = jsonify({
                "ok": True,
                "data": payload,
                "updatedTs": updated_ts
            })
            return _adicionar_headers_cors_ce(resp), 200

        body = request.get_json(silent=True) or {}
        payload = body.get("data")
        if not isinstance(payload, dict):
            resp = jsonify({"ok": False, "error": "Payload 'data' inválido"})
            return _adicionar_headers_cors_ce(resp), 400

        with conn:
            with conn.cursor() as cursor:
                garantir_tabela_ce_estado(cursor)
                cursor.execute("""
                    UPDATE ce_platform_state
                    SET payload = %s::jsonb,
                        updated_at = NOW()
                    WHERE id = 1
                    RETURNING EXTRACT(EPOCH FROM updated_at);
                """, (json.dumps(payload),))
                row = cursor.fetchone()
                updated_ts = float(row[0]) if row and row[0] is not None else 0.0

        resp = jsonify({
            "ok": True,
            "updatedTs": updated_ts
        })
        return _adicionar_headers_cors_ce(resp), 200
    except Exception as e:
        resp = jsonify({"ok": False, "error": str(e)})
        return _adicionar_headers_cors_ce(resp), 500
    finally:
        conn.close()
        
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
