"""Mídia recebida (áudio, foto...) e chat do painel (conversas, resposta em texto dentro das 24 h)."""
import hashlib
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta

import pytest

import app as servico
import eventos
import whatsapp
from test_gateway import TOKEN, _get, _msg, _post, _webhook, falsos, http  # noqa: F401 (fixtures)

AUDIO = b'OggS' + b'\x00' * 100


@pytest.fixture
def midia(monkeypatch, falsos):  # noqa: F811
    """Pasta de mídia temporária e um cliente falso que 'baixa' da Meta."""
    _, _, cliente = falsos
    cliente.baixados, cliente.falhar_midia = [], False

    def baixar(midia_id, max_bytes):
        if cliente.falhar_midia:
            raise whatsapp.ErroEnvio('HTTP 404 100 media not found')
        cliente.baixados.append(midia_id)
        return AUDIO
    cliente.baixar_midia = baixar
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as pasta:
        monkeypatch.setitem(servico.CONFIG, 'midia_dir', pasta)
        while not servico._fila_midia.empty():
            servico._fila_midia.get_nowait()
        servico._na_fila.clear()
        yield cliente, pasta


def _audio(wamid='a1', de='5519900001111', midia_id='99887766'):
    return _webhook([_msg(wamid, 'audio', de=de, conteudo={'id': midia_id, 'mime_type': 'audio/ogg; codecs=opus',
                                                           'sha256': 'x', 'voice': True})])


def _id_evento(wamid):
    return next(e['id'] for e in servico.registro.listar() if e['wamid'] == wamid)


# ---------------------------------------------------------------- mídia

def test_audio_recebido_guarda_o_id_da_midia_e_vai_para_a_fila(http, midia):
    assert _post(http, _audio()).status_code == 200
    ev = servico.registro.listar()[0]
    assert (ev['tipo'], ev['midia_id'], ev['midia_mime']) == ('audio', '99887766', 'audio/ogg; codecs=opus')
    assert servico._fila_midia.get_nowait() == ev['id']
    servico.enfileirar_midia(ev['id'])            # a varredura achando o mesmo id não enfileira de novo
    assert servico._fila_midia.empty()


def test_download_grava_o_arquivo_e_a_api_devolve_com_o_tipo_certo(http, midia):
    cliente, pasta = midia
    _post(http, _audio())
    id_ev = _id_evento('a1')
    caminho = servico.baixar_midia(id_ev)
    assert caminho.read_bytes() == AUDIO and caminho.name == f'{id_ev}.ogg'
    assert servico.baixar_midia(id_ev) == caminho and cliente.baixados == ['99887766']  # não baixa de novo
    r = _get(http, f'/interno/midia/{id_ev}')
    assert r.status_code == 200 and r.data == AUDIO and r.mimetype == 'audio/ogg'
    r.close()
    ev = next(e for e in _get(http, '/interno/eventos').get_json()['eventos'] if e['id'] == id_ev)
    assert ev['tem_midia'] is True and ev['midia_baixada'] is True
    assert 'midia_id' not in ev and 'midia_arquivo' not in ev   # o id da Meta e o nome do arquivo não saem


def test_api_baixa_na_hora_se_ainda_nao_baixou_e_mostra_o_erro(http, midia):
    cliente, _ = midia
    _post(http, _audio())
    id_ev = _id_evento('a1')
    cliente.falhar_midia = True
    r = _get(http, f'/interno/midia/{id_ev}')
    assert r.status_code == 502 and 'media not found' in r.get_json()['erro']
    for _ in range(2):
        servico.baixar_midia(id_ev)
    assert servico.registro.midias_pendentes() == []        # 3 tentativas: a varredura desiste
    cliente.falhar_midia = False
    r = _get(http, f'/interno/midia/{id_ev}')               # quem abre no painel ainda pode tentar
    assert r.status_code == 200 and r.data == AUDIO
    r.close()


def test_api_de_midia_sem_arquivo_e_404(http, midia):
    _post(http, _webhook([_msg('t1', body='oi')]))
    assert _get(http, f"/interno/midia/{_id_evento('t1')}").status_code == 404
    assert _get(http, '/interno/midia/999').status_code == 404


def test_api_de_midia_exige_token(http, midia):
    assert _get(http, '/interno/midia/1', token=None).status_code == 401


def test_limpeza_apaga_midia_velha(midia):
    _, pasta = midia
    velho, novo = os.path.join(pasta, '1.ogg'), os.path.join(pasta, '2.ogg')
    for arq in (velho, novo):
        with open(arq, 'wb') as f:
            f.write(b'x')
    antigo = time.time() - 31 * 86400
    os.utime(velho, (antigo, antigo))
    assert servico._limpar_midia() == 1 and os.path.exists(novo) and not os.path.exists(velho)


class _Resp:
    def __init__(self, status=200, json=None, corpo=b'', url=''):
        self.status_code, self._json, self.corpo, self.url = status, json, corpo, url

    def json(self):
        return self._json

    def iter_content(self, n):
        yield self.corpo

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Sessao:
    def __init__(self, url, corpo, sha=None, tamanho=None, url_final=None):
        self.info = {'url': url, 'mime_type': 'audio/ogg', 'sha256': sha or hashlib.sha256(corpo).hexdigest(),
                     'file_size': tamanho if tamanho is not None else len(corpo)}
        self.corpo, self.url_final, self.pedidos = corpo, url_final or url, []

    def get(self, url, **k):
        self.pedidos.append((url, k.get('headers')))
        if url.startswith(whatsapp.GRAPH):
            return _Resp(json=self.info)
        return _Resp(corpo=self.corpo, url=self.url_final)


def test_cliente_baixa_midia_da_meta_com_token():
    s = _Sessao('https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1', AUDIO)
    c = whatsapp.Cliente('tk', '111', 't', sessao=s)
    assert c.baixar_midia('12345678', 1024) == AUDIO
    assert s.pedidos[0][0] == f'{whatsapp.GRAPH}/12345678'
    assert all(h == {'Authorization': 'Bearer tk'} for _, h in s.pedidos)


@pytest.mark.parametrize('sessao, trecho', [
    (_Sessao('https://evil.example.com/x', AUDIO), 'fora dos servidores'),
    (_Sessao('http://lookaside.fbsbx.com/x', AUDIO), 'fora dos servidores'),
    (_Sessao('https://lookaside.fbsbx.com.evil.com/x', AUDIO), 'fora dos servidores'),
    (_Sessao('https://lookaside.fbsbx.com/x', AUDIO, url_final='https://evil.example.com/y'), 'redirecionado'),
    (_Sessao('https://lookaside.fbsbx.com/x', AUDIO, sha='0' * 64), 'sha256'),
    (_Sessao('https://lookaside.fbsbx.com/x', AUDIO, tamanho=10 ** 9), 'grande demais'),
    (_Sessao('https://lookaside.fbsbx.com/x', b'y' * 5000, tamanho=0), 'grande demais'),
])
def test_cliente_recusa_midia_suspeita(sessao, trecho):
    with pytest.raises(whatsapp.ErroEnvio, match=trecho):
        whatsapp.Cliente('tk', '111', 't', sessao=sessao).baixar_midia('12345678', 1024)


def test_itens_do_webhook_le_a_midia():
    dados = _webhook([_msg('d1', 'document', conteudo={'id': '55667788', 'mime_type': 'application/pdf',
                                                       'filename': 'nota.pdf', 'caption': 'segue'}),
                      _msg('d2', 'location', conteudo={'latitude': 1}),
                      _msg('d3', 'image', conteudo={'id': '../../etc', 'mime_type': 'image/jpeg'})])
    m = whatsapp.itens_do_webhook(dados, '111')['mensagens']
    assert (m[0]['midia_id'], m[0]['midia_nome'], m[0]['texto']) == ('55667788', 'nota.pdf', 'segue')
    assert m[1]['midia_id'] is None and m[2]['midia_id'] is None   # id fora do formato não é usado


# ---------------------------------------------------------------- conversas

def _enviar(http, cid, texto='Bom dia, já estamos vendo', usuario='joao'):
    return http.post(f'/interno/conversas/{cid}/mensagens', json={'texto': texto, 'usuario': usuario},
                     headers={'X-Painel-Token': TOKEN})


def test_conversas_agrupam_por_contato_sem_o_telefone_completo(http, midia):
    dados = _webhook([_msg('c1', body='bom dia', de='5519900002222')])
    dados['entry'][0]['changes'][0]['value']['contacts'] = [{'wa_id': '5519900002222', 'profile': {'name': 'Zé'}}]
    _post(http, dados)
    _post(http, _audio('c2', de='5519900002222'))
    _post(http, _webhook([_msg('c3', body='oi', de='5511988887777')]))
    r = _get(http, '/interno/conversas').get_json()
    assert [c['telefone_final'] for c in r['conversas']] == ['7777', '2222']
    ze = r['conversas'][1]
    assert ze['nome_perfil'] == 'Zé' and ze['total'] == 2 and ze['janela_aberta'] is True
    assert ze['ultimo']['tipo'] == 'audio'
    assert '19900002222' not in str(r) and '988887777' not in str(r)


def test_responder_pelo_chat_manda_texto_para_quem_escreveu_e_registra_o_usuario(http, midia):
    cliente, _ = midia
    _post(http, _webhook([_msg('c1', body='o portão está fechado', de='551900002222')]))  # sem o 9: como a Meta manda
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    r = _enviar(http, cid)
    assert r.status_code == 200 and r.get_json()['ok'] is True
    assert cliente.textos == [('551900002222', 'Bom dia, já estamos vendo')]
    conversa = _get(http, f'/interno/conversas/{cid}').get_json()
    assert [(e['categoria'], e['usuario']) for e in conversa['eventos']] == [('mensagem', None), ('envio', 'joao')]
    assert conversa['eventos'][1]['handler'] == 'chat' and conversa['telefone_final'] == '2222'
    # o status da mensagem do chat aparece na mesma conversa
    _post(http, _webhook(statuses=[{'id': 'wamid.conf', 'status': 'read', 'recipient_id': '551900002222'}]))
    ultimo = _get(http, f'/interno/conversas/{cid}').get_json()['eventos'][-1]
    assert (ultimo['categoria'], ultimo['tipo'], ultimo['origem']) == ('status', 'read', 'chat')


def test_conversa_inclui_pergunta_enviada_ao_mesmo_motorista_com_ou_sem_o_9(http, midia):
    servico.registro.envio('pergunta_prazo', 'template', '5519988887777', wamid='wamid.p5', texto='pergunta 5')
    _post(http, _webhook([_msg('c1', body='bom dia', de='551988887777')]))
    conversas = _get(http, '/interno/conversas').get_json()['conversas']
    assert len(conversas) == 1 and conversas[0]['total'] == 2


def test_fora_da_janela_de_24h_nao_envia(http, midia, monkeypatch):
    cliente, _ = midia
    _post(http, _webhook([_msg('c1', body='oi')]))
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    depois = datetime.now() + timedelta(hours=24, minutes=1)
    monkeypatch.setattr(eventos, '_agora', lambda: depois)
    assert _get(http, f'/interno/conversas/{cid}').get_json()['janela_aberta'] is False
    r = _enviar(http, cid)
    assert r.status_code == 409 and '24 h' in r.get_json()['erro'] and cliente.textos == []


def test_conversa_so_com_envio_nao_tem_janela(http, midia):
    servico.registro.envio('pergunta_prazo', 'template', '5519988887777', wamid='wamid.p5', texto='pergunta 5')
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    assert _enviar(http, cid).status_code == 409


@pytest.mark.parametrize('corpo', [{'texto': '', 'usuario': 'joao'}, {'texto': 'oi'},
                                   {'texto': 'x' * 1001, 'usuario': 'joao'}, {'texto': 'oi', 'usuario': 'Jo ao'}])
def test_chat_recusa_pedido_invalido(http, midia, corpo):
    _post(http, _webhook([_msg('c1', body='oi')]))
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    r = http.post(f'/interno/conversas/{cid}/mensagens', json=corpo, headers={'X-Painel-Token': TOKEN})
    assert r.status_code == 400


def test_chat_em_dry_run_nao_envia(http, midia, monkeypatch):
    cliente, _ = midia
    monkeypatch.setitem(servico.CONFIG, 'dry_run', True)
    _post(http, _webhook([_msg('c1', body='oi')]))
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    assert _enviar(http, cid).status_code == 409 and cliente.textos == []


def test_falha_da_meta_no_chat_fica_registrada(http, midia):
    cliente, _ = midia

    def falha(telefone, texto):
        raise whatsapp.ErroEnvio('HTTP 400 131047 Re-engagement message')
    cliente.enviar_texto = falha
    _post(http, _webhook([_msg('c1', body='oi')]))
    cid = _get(http, '/interno/conversas').get_json()['conversas'][0]['id']
    r = _enviar(http, cid)
    assert r.status_code == 502 and '131047' in r.get_json()['erro']
    envio = _get(http, f'/interno/conversas/{cid}').get_json()['eventos'][-1]
    assert (envio['resultado'], envio['usuario']) == ('FALHA', 'joao')


def test_conversa_inexistente(http, midia):
    assert _get(http, '/interno/conversas/999').status_code == 404
    assert _enviar(http, 999).status_code == 404


def test_banco_antigo_ganha_as_colunas_e_a_chave_das_conversas():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as pasta:
        arq = f'{pasta}/antigo.db'
        conn = sqlite3.connect(arq)
        conn.execute("CREATE TABLE eventos (id INTEGER PRIMARY KEY, chave TEXT UNIQUE, quando TEXT NOT NULL, quando_meta TEXT, "
                     "categoria TEXT NOT NULL, tipo TEXT, origem TEXT, wamid TEXT, contexto TEXT, telefone TEXT, payload TEXT, "
                     "texto TEXT, handler TEXT, resultado TEXT, erro TEXT, estado TEXT NOT NULL DEFAULT 'ok', "
                     "tentativas INTEGER NOT NULL DEFAULT 1, atualizado TEXT, nome_perfil TEXT)")
        agora = datetime.now().isoformat(timespec='seconds')
        conn.execute("INSERT INTO eventos (quando, categoria, tipo, telefone, texto) VALUES (?, 'mensagem', 'TEXTO', "
                     "'551988887777', 'oi')", (agora,))
        conn.execute("INSERT INTO eventos (quando, categoria, tipo, telefone, resultado) VALUES (?, 'mensagem', 'TEXTO', "
                     "'5511900001111', 'OUTRO_NUMERO')", (agora,))
        conn.commit()
        conn.close()
        reg = eventos.Registro(arq)
        conversas = reg.conversas()
        assert len(conversas) == 1 and conversas[0]['telefone'] == '551988887777'
        assert reg.listar()[0]['midia_id'] is None
