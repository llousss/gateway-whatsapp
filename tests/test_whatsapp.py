import hashlib
import hmac
import json

import pytest

import whatsapp


@pytest.mark.parametrize('entrada, esperado', [
    ('011987654321', '5511987654321'),
    ('(11) 98765-4321', '5511987654321'),
    ('5511987654321', '5511987654321'),
    ('551187654321', '551187654321'),
    ('+55 (55) 99123-4567', '5555991234567'),
    ('55991234567', '5555991234567'),   # DDD 55 sem o código do país
    ('1234', ''),
    ('', ''),
    (None, ''),
])
def test_normalizar_telefone(entrada, esperado):
    assert whatsapp.normalizar_telefone(entrada) == esperado


def test_chave_igual_com_e_sem_o_nove():
    assert whatsapp.chave_telefone('5511987654321') == whatsapp.chave_telefone('551187654321') == '1187654321'
    assert whatsapp.chave_telefone('011987654321') == '1187654321'
    assert whatsapp.chave_telefone('abc') == ''


def test_mascarar_mostra_so_o_fim():
    assert whatsapp.mascarar('5511987654321') == '*********4321'


def test_payload_ida_e_volta():
    assert whatsapp.ler_payload(whatsapp.payload_botao(42, 'SIM')) == (42, 'SIM')
    assert whatsapp.ler_payload('PERG:7:NAO') == (7, 'NAO')
    for ruim in (None, '', 'PERG:x:SIM', 'PERG:1:TALVEZ', 'OUTRO:1:SIM', 'PERG:1:SIM:extra'):
        assert whatsapp.ler_payload(ruim) is None


@pytest.mark.parametrize('texto, esperado', [
    ('Sim', 'SIM'), ('s', 'SIM'), ('Já descarreguei', 'SIM'), ('ja foi feita', 'SIM'), ('carregado!', 'SIM'),
    ('Não', 'NAO'), ('nao', 'NAO'), ('Ainda não', 'NAO'), ('ainda aguardando', 'NAO'),
    ('sim, mas não terminei', 'NAO'), ('ok', None), ('bom dia', None), ('', None), (None, None),
    ('sim ' * 20, None),
])
def test_interpretar_texto(texto, esperado):
    assert whatsapp.interpretar_texto(texto) == esperado


def test_assinatura():
    corpo = b'{"a":1}'
    sig = 'sha256=' + hmac.new(b'segredo', corpo, hashlib.sha256).hexdigest()
    assert whatsapp.assinatura_valida(corpo, sig, 'segredo')
    assert not whatsapp.assinatura_valida(corpo + b' ', sig, 'segredo')
    assert not whatsapp.assinatura_valida(corpo, sig, 'outro')
    assert not whatsapp.assinatura_valida(corpo, sig, '')       # sem app secret configurado: recusa tudo
    assert not whatsapp.assinatura_valida(corpo, None, 'segredo')
    assert not whatsapp.assinatura_valida(corpo, sig.replace('sha256=', 'sha1='), 'segredo')


def _webhook(mensagens, phone_id='111', statuses=None):
    return {'object': 'whatsapp_business_account', 'entry': [{'id': 'waba', 'changes': [{'field': 'messages', 'value': {
        'messaging_product': 'whatsapp', 'metadata': {'phone_number_id': phone_id},
        'messages': mensagens, **({'statuses': statuses} if statuses else {})}}]}]}


def test_eventos_botao_texto_e_interativo():
    dados = _webhook([
        {'from': '5511987654321', 'id': 'w1', 'type': 'button', 'button': {'payload': 'PERG:5:SIM', 'text': 'Sim'}},
        {'from': '5511987654321', 'id': 'w2', 'type': 'text', 'text': {'body': 'não'}},
        {'from': '5511987654321', 'id': 'w3', 'type': 'interactive',
         'interactive': {'type': 'button_reply', 'button_reply': {'id': 'PERG:6:NAO', 'title': 'Não'}}},
        {'from': '5511987654321', 'id': 'w4', 'type': 'image', 'image': {}},
    ])
    ev = whatsapp.eventos_do_webhook(dados, '111')
    assert [(e['wamid'], e['tipo'], e['payload']) for e in ev] == [
        ('w1', 'BOTAO', 'PERG:5:SIM'), ('w2', 'TEXTO', None), ('w3', 'BOTAO', 'PERG:6:NAO')]
    assert ev[1]['texto'] == 'não'


def test_eventos_de_outro_numero_ou_formato_errado_sao_ignorados():
    msg = [{'from': '1', 'id': 'w', 'type': 'text', 'text': {'body': 'sim'}}]
    assert whatsapp.eventos_do_webhook(_webhook(msg, phone_id='999'), '111') == []
    assert whatsapp.eventos_do_webhook({'object': 'page'}, '111') == []
    assert whatsapp.eventos_do_webhook([], '111') == []
    assert whatsapp.eventos_do_webhook({'object': 'whatsapp_business_account', 'entry': [None]}, '111') == []


def test_falhas_de_entrega():
    dados = _webhook([], statuses=[{'id': 'w9', 'status': 'failed', 'errors': [{'code': 131026, 'title': 'Undeliverable'}]},
                                   {'id': 'w8', 'status': 'read'}])
    assert whatsapp.falhas_de_entrega(dados) == [('w9', '131026 Undeliverable')]
    assert whatsapp.falhas_de_entrega('lixo') == []


class _Resposta:
    def __init__(self, status, dados):
        self.status_code, self._dados = status, dados

    def json(self):
        if self._dados is None:
            raise ValueError
        return self._dados


class _Sessao:
    def __init__(self, resposta):
        self.resposta, self.chamadas = resposta, []

    def post(self, url, json=None, timeout=None, headers=None):
        self.chamadas.append({'url': url, 'json': json, 'headers': headers})
        return self.resposta


def test_enviar_pergunta_monta_template_com_payloads():
    sessao = _Sessao(_Resposta(200, {'messages': [{'id': 'wamid.X'}]}))
    cli = whatsapp.Cliente('tok', '111', 'alerta_tempo_cliente', sessao=sessao)
    assert cli.enviar_pergunta('5511987654321', 12, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta') == 'wamid.X'
    ch = sessao.chamadas[0]
    assert ch['url'].endswith('/111/messages') and ch['headers']['Authorization'] == 'Bearer tok'
    tpl = ch['json']['template']
    assert tpl['name'] == 'alerta_tempo_cliente' and tpl['language'] == {'code': 'pt_BR'}
    assert [p['text'] for p in tpl['components'][0]['parameters']] == ['Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta']
    assert [c['parameters'][0]['payload'] for c in tpl['components'][1:]] == ['PERG:12:SIM', 'PERG:12:NAO']
    assert [c['index'] for c in tpl['components'][1:]] == ['0', '1']
    json.dumps(ch['json'])  # serializável


def test_erro_da_meta_vira_erro_envio_sem_token():
    sessao = _Sessao(_Resposta(400, {'error': {'code': 132001, 'message': 'Template name does not exist'}}))
    cli = whatsapp.Cliente('tok-secreto', '111', 'x', sessao=sessao)
    with pytest.raises(whatsapp.ErroEnvio) as erro:
        cli.enviar_texto('5511987654321', 'oi')
    assert '132001' in str(erro.value) and 'tok-secreto' not in str(erro.value)
    with pytest.raises(whatsapp.ErroEnvio):
        whatsapp.Cliente('t', '1', 'x', sessao=_Sessao(_Resposta(200, None))).enviar_texto('1', 'oi')
