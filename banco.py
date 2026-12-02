"""Acesso ao banco do ERP. Único arquivo do serviço que conecta no banco.

O serviço só chama as quatro procedures da pergunta ao motorista (criadas no banco do ERP por scripts SQL mantidos
em outro repositório); o login dele só precisa de EXECUTE nelas. Nenhum SELECT/UPDATE direto em tabela, nenhum SQL montado com texto
recebido: os valores vão sempre como parâmetro (?).

Conexão curta (abre, chama, fecha), autocommit (cada procedure é uma operação) e APP=gateway-whatsapp (aparece no
sp_who/Activity Monitor do DBA). Chaves DB_* padrão dos sistemas da empresa; valores nunca vão para o log.
"""
import os

try:
    import pyodbc
except ImportError:  # o app sobe e mostra o erro no log
    pyodbc = None

TIMEOUT_LOGIN = 10
TIMEOUT_CONSULTA = 20
APP = 'gateway-whatsapp'

_SQL_PENDENTES = 'EXEC dbo.sp_perguntas_pendentes'
_SQL_ENVIADA = ('EXEC dbo.sp_pergunta_enviada @ID = ?, @SUCESSO = ?, @WAMID = ?, @TELEFONE_ENVIO = ?, '
                '@TELEFONE_CHAVE = ?, @ERRO = ?')
_SQL_RESPOSTA = ('EXEC dbo.sp_pergunta_resposta @ID = ?, @TELEFONE_CHAVE = ?, @RESPOSTA = ?, @ORIGEM = ?, '
                 '@TEXTO = ?, @WAMID_CONTEXTO = ?')
_SQL_ABERTAS = 'EXEC dbo.sp_perguntas_abertas @HORAS = ?'
COMANDOS = (_SQL_PENDENTES, _SQL_ENVIADA, _SQL_RESPOSTA, _SQL_ABERTAS)


class ErroBanco(Exception):
    pass


def _conectar():
    if pyodbc is None:
        raise ErroBanco('pyodbc não instalado (pip install -r requirements.txt)')
    driver = os.environ.get('DB_DRIVER', '{ODBC Driver 17 for SQL Server}')
    server = os.environ.get('DB_SERVER', 'localhost')
    database = os.environ.get('DB_DATABASE', 'erp')
    if os.environ.get('DB_TRUSTED_CONNECTION', 'no').strip().lower() in ('yes', 'sim', '1', 'true'):
        credenciais = 'Trusted_Connection=yes'
    else:
        credenciais = f"UID={os.environ.get('DB_USERNAME', 'sa')};PWD={os.environ.get('DB_PASSWORD', '')}"
    conn_str = f'DRIVER={driver};SERVER={server};DATABASE={database};{credenciais};APP={APP}'
    try:
        conn = pyodbc.connect(conn_str, timeout=TIMEOUT_LOGIN, autocommit=True)
    except pyodbc.Error as erro:
        raise ErroBanco(f'sem conexão com o banco ({type(erro).__name__})') from None
    conn.timeout = TIMEOUT_CONSULTA
    return conn


def _executar(sql, parametros=()):
    conn = _conectar()
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql, parametros)
            while cur.description is None and cur.nextset():  # pula contagens de linhas, se houver
                pass
            if cur.description is None:
                return []
            colunas = [c[0] for c in cur.description]
            return [dict(zip(colunas, linha)) for linha in cur.fetchall()]
        except pyodbc.Error as erro:
            raise ErroBanco(f'erro no banco: {erro.args[0] if erro.args else type(erro).__name__}') from None
        finally:
            cur.close()
    finally:
        conn.close()


def perguntas_pendentes():
    """Perguntas a enviar: ID, PLACA, TIPO_OPERACAO, CLIENTE_NOME, DATA_CHEGADA, MOTORISTA_ID, NOME_MOTORISTA,
    TELEFONE, TENTATIVAS e, no banco com a pergunta a cada hora, HORA (1/2/3) e MINUTOS_PRAZO (30 ou 10). Sem essas
    colunas (banco antigo) ou com NULL, quem chama trata como HORA 3 e 30 min (whatsapp.hora_da_pergunta)."""
    return _executar(_SQL_PENDENTES)


def registrar_envio(id_pergunta, sucesso, wamid=None, telefone_envio=None, telefone_chave=None, erro=None):
    _executar(_SQL_ENVIADA, (int(id_pergunta), 1 if sucesso else 0, wamid, telefone_envio, telefone_chave,
                             (erro or None) and str(erro)[:500]))


def registrar_resposta(resposta, origem, id_pergunta=None, telefone_chave=None, texto=None, wamid_contexto=None):
    """origem 'BOTAO'/'TEXTO' (webhook) ou 'PAINEL' (manual, exige id_pergunta; aceita também pergunta que falhou ou
    não saiu, até 24 h). Devolve {'RESULTADO', 'ID', 'PLACA', 'TIPO_OPERACAO', 'CLIENTE_NOME', 'RESPOSTA'} e, no
    banco novo, também HORA e PRAZO_RESPOSTA (fim do prazo da visita, pode ser NULL). RESULTADO: REGISTRADA,
    JA_RESPONDIDA (também se a visita já tem SIM em outra pergunta), EXPIRADA, PRAZO_ENCERRADO (passou o prazo da
    pergunta das 3 h da visita: nada é aceito), NAO_ENCONTRADA ou INVALIDA."""
    linhas = _executar(_SQL_RESPOSTA, (id_pergunta, telefone_chave or None, resposta, origem,
                                       (texto or None) and str(texto)[:200], wamid_contexto or None))
    return linhas[0] if linhas else {'RESULTADO': 'NAO_ENCONTRADA'}


def perguntas_abertas(horas=24):
    """Só leitura (painel): perguntas criadas nas últimas `horas` h, mais novas primeiro, com o que aconteceu na visita
    (ALERTA_3H, ALERTA_SAIDA), TELEFONE_FINAL (4 dígitos) e PODE_RESPONDER_PAINEL; no banco novo também HORA,
    ID_VISITA, PRAZO_RESPOSTA e ALERTA_HORA. Colunas vêm como o banco mandar (o gateway só repassa)."""
    return _executar(_SQL_ABERTAS, (min(max(int(horas), 1), 720),))
