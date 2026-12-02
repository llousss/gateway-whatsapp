"""Carrega a configuração: variáveis do processo, .env da pasta do sistema e o arquivo comum.env.

Mesmo módulo nos outros sistemas internos que usam a configuração comum.

Precedência (quem vem antes ganha; nada é sobrescrito):
    1. variável de ambiente real do processo;
    2. .env da pasta do sistema (base_dir);
    3. comum.env mais próximo, procurado em base_dir e em até `niveis` pastas acima (para no
       primeiro encontrado e na raiz do drive). Com a variável de ambiente CONFIG_COMUM_ENV, usa
       exatamente esse arquivo (relativo: a partir de base_dir) e não procura.

Uma chave vazia no .env local (CHAVE=) conta como definida: o comum.env não a preenche.
Uma linha só com o nome (CHAVE, sem "=") é ignorada, como no load_dotenv.

GOOGLE_APPLICATION_CREDENTIALS relativo vale a partir da pasta do arquivo que definiu a chave (da
variável do processo, a partir de base_dir). Se ninguém definir, usa o credenciais.json de base_dir
ou, se não houver, o que estiver ao lado do comum.env. O caminho vai absoluto para os.environ.

Onde fica o comum.env: numa pasta acima das pastas dos sistemas (no servidor e no ERP web), com acesso
restrito. Nunca no git nem dentro do pacote do executável.
"""
import logging
import os

from dotenv import dotenv_values

NOME_COMUM = 'comum.env'
CHAVE_CREDENCIAIS = 'GOOGLE_APPLICATION_CREDENTIALS'
CREDENCIAIS_PADRAO = 'credenciais.json'

log = logging.getLogger(__name__)


def procurar_comum(base_dir, nome_comum=NOME_COMUM, niveis=3):
    """Caminho do arquivo comum mais próximo, ou None."""
    explicito = os.environ.get('CONFIG_COMUM_ENV')
    if explicito:
        caminho = os.path.abspath(os.path.join(base_dir, explicito))
        if os.path.isfile(caminho):
            return caminho
        log.warning('CONFIG_COMUM_ENV aponta para um arquivo que não existe: %s', caminho)
        return None
    pasta = os.path.abspath(base_dir)
    for _ in range(niveis + 1):
        candidato = os.path.join(pasta, nome_comum)
        if os.path.isfile(candidato):
            return candidato
        acima = os.path.dirname(pasta)
        if acima == pasta:  # raiz do drive
            break
        pasta = acima
    return None


def carregar(base_dir, nome_comum=NOME_COMUM, niveis=3):
    """Preenche os.environ só com as chaves ausentes; devolve os arquivos usados, do que mais vale ao que menos vale."""
    base_dir = os.path.abspath(base_dir)
    comum = procurar_comum(base_dir, nome_comum, niveis)
    usados = []
    origem = {}  # chave -> pasta do arquivo que a definiu
    for arquivo in (os.path.join(base_dir, '.env'), comum):
        if not arquivo or not os.path.isfile(arquivo) or any(os.path.samefile(arquivo, u) for u in usados):
            continue
        usados.append(arquivo)
        for chave, valor in dotenv_values(arquivo).items():
            if valor is None or chave in os.environ:
                continue
            os.environ[chave] = valor
            origem[chave] = os.path.dirname(arquivo)
    _resolver_credenciais(base_dir, comum, origem)
    return usados


def _resolver_credenciais(base_dir, comum, origem):
    valor = os.environ.get(CHAVE_CREDENCIAIS)
    if valor:
        os.environ[CHAVE_CREDENCIAIS] = os.path.abspath(
            os.path.join(origem.get(CHAVE_CREDENCIAIS, base_dir), valor))
        return
    for pasta in [base_dir] + ([os.path.dirname(comum)] if comum else []):
        candidato = os.path.join(pasta, CREDENCIAIS_PADRAO)
        if os.path.isfile(candidato):
            os.environ[CHAVE_CREDENCIAIS] = candidato
            return
