"""Roteamento das mensagens recebidas para os tratadores (handlers) registrados.

Cada uso do WhatsApp registra um tratador com:
  - prefixos: payloads de botão/lista que são dele (ex.: 'PERG:' da pergunta de 1 h/2 h/3 h no cliente). O payload é definido por
    quem envia a mensagem com botões, então cada uso escolhe um prefixo próprio;
  - texto_livre: se também tenta entender mensagens escritas (sem payload). Os de texto livre são tentados na
    ordem em que foram registrados; o primeiro que assumir a mensagem fica com ela.

A função do tratador recebe a mensagem (dict de whatsapp.itens_do_webhook) e devolve o resultado (texto curto,
ex.: 'REGISTRADA') ou None quando a mensagem não é com ele. Exceção = falha de gravação: o webhook devolve 500 e a
Meta entrega de novo.

Mensagem que nenhum tratador assumiu fica como 'CAIXA_ENTRADA' no registro (eventos.py).

Próximos usos (ainda não implementados): 'PV:' (programação de veículo) e 'VAZIO:' (deslocamento vazio), quando
os bots BOT_PROGRAMACAO/BOT_DESLOCAMENTO passarem a mandar botões com esses prefixos.
"""
import re
from dataclasses import dataclass, field

CAIXA_ENTRADA = 'CAIXA_ENTRADA'
_NOME = re.compile(r'^[a-z][a-z0-9_]{1,40}$')


@dataclass
class Tratador:
    nome: str
    funcao: object
    prefixos: tuple = field(default_factory=tuple)
    texto_livre: bool = False


class Roteador:
    def __init__(self):
        self.tratadores = []

    def registrar(self, nome, funcao, prefixos=(), texto_livre=False):
        if not _NOME.match(nome) or any(t.nome == nome for t in self.tratadores):
            raise ValueError(f'nome de tratador inválido ou repetido: {nome!r}')
        prefixos = tuple(prefixos)
        for p in prefixos:
            if not p or any(p.startswith(q) or q.startswith(p) for t in self.tratadores for q in t.prefixos):
                raise ValueError(f'prefixo vazio ou em conflito com outro tratador: {p!r}')
        self.tratadores.append(Tratador(nome, funcao, prefixos, texto_livre))

    def nomes(self):
        return [t.nome for t in self.tratadores]

    def para_payload(self, payload):
        payload = str(payload or '').strip()
        return next((t for t in self.tratadores if any(payload.startswith(p) for p in t.prefixos)), None)

    def rotear(self, msg):
        """Devolve (nome do tratador, resultado) ou (None, CAIXA_ENTRADA).
        Com payload, só o dono do prefixo é chamado; sem payload, os de texto livre, em ordem."""
        if msg.get('payload'):
            t = self.para_payload(msg['payload'])
            candidatos = [t] if t else []
        elif msg.get('tipo') == 'TEXTO':
            candidatos = [t for t in self.tratadores if t.texto_livre]
        else:
            candidatos = []
        for t in candidatos:
            try:
                resultado = t.funcao(msg)
            except Exception as erro:
                erro.tratador = t.nome  # para o registro saber quem falhou
                raise
            if resultado is not None:
                return t.nome, resultado
        return None, CAIXA_ENTRADA
