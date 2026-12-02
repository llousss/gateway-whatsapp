import os
import sys
from pathlib import Path

# configuração de teste ANTES de importar o app (o app lê o ambiente ao importar); nada aqui fala com a Meta ou o banco
os.environ.update({
    'WHATSAPP_TOKEN': 'token-teste', 'WHATSAPP_PHONE_ID': '111', 'WHATSAPP_APP_SECRET': 'segredo-teste',
    'WHATSAPP_VERIFY_TOKEN': 'verifica-teste', 'MODO_VALIDACAO': '1', 'WA_TELEFONE_VALIDACAO': '019900001111',
    'DB_SERVER': 'nenhum', 'DB_DATABASE': 'nenhum',
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def registro_isolado(monkeypatch):
    """Cada teste com um registro local (SQLite) novo: nada é gravado na pasta do serviço."""
    import tempfile
    import app as servico
    import eventos
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as pasta:
        novo = eventos.Registro(Path(pasta) / 'eventos.db')
        monkeypatch.setattr(servico, 'registro', novo)
        yield novo
