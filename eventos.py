"""Registro local (SQLite) de tudo o que passa pelo WhatsApp neste serviço. Não toca no banco do ERP.

Uma linha por evento, guardada por RETENCAO_DIAS (padrão 30):
  categoria 'mensagem'  mensagem recebida (qualquer tipo), com o tratador (handler) que cuidou dela e o resultado;
                        sem tratador = 'CAIXA_ENTRADA'
            'status'    sent/delivered/read/failed das mensagens que o número enviou (deste serviço ou dos bots);
                        origem = tratador que enviou (achado pelo wamid) ou 'outro' (bots BOT_PROGRAMACAO etc.)
            'envio'     mensagem enviada por este serviço (pergunta, confirmação, chat do painel com o usuário) ou
                        avisada por um bot (handler = bot_programacao, bot_deslocamento, bot_viagem: POST /interno/envios), com
                        template, parâmetros, nome do motorista no cadastro, placa e referência (Programação 123...)
            'painel'    resposta registrada à mão pelo painel
            'outro'     mudança de outro campo do webhook
Mais a tabela `recusas` (POST do webhook com assinatura inválida, contados por minuto: um ataque não enche o disco)
e a `perguntas_enviadas`: uma linha por pergunta que este serviço mandou (telefone usado no envio, nome, operação,
cliente, HORA, prazo, hora do envio e WAMID), com o lembrete dela ("ainda estou aguardando a sua resposta": quando foi
marcado, WAMID e resultado). Serve para o lembrete sair uma vez só (também depois de reiniciar) e para trocar o
contexto de uma resposta escrita que cita o lembrete pelo WAMID da pergunta. Mesma retenção dos eventos.

A chave (`chave`, única) faz a deduplicação: 'm:<wamid>' para mensagens e 's:<wamid>:<status>' para status.
Mídia recebida (áudio, foto...): midia_id da Meta na linha da mensagem; o arquivo baixado fica na pasta de mídia
(midia_arquivo = nome do arquivo lá). Conversas: eventos agrupados por chave_tel (DDD + 8 últimos dígitos, como no
banco) com um id pequeno na tabela `conversas`, para o painel abrir a conversa sem receber o telefone.
Uma conexão por operação (o Waitress usa várias threads), WAL e busy_timeout.
"""
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from whatsapp import chave_telefone

LIMITE_LISTA = 500
LIMITE_CONVERSA = 300
JANELA_24H = timedelta(hours=24)  # a Meta só aceita texto livre até 24 h depois da última mensagem do contato
MIDIA_TENTATIVAS = 3
REPROCESSAR_APOS = timedelta(minutes=10)  # 'processando' parado há mais que isso (processo caiu no meio) volta a valer
_COLUNAS = ('id', 'quando', 'quando_meta', 'categoria', 'tipo', 'origem', 'wamid', 'contexto', 'telefone', 'payload',
            'texto', 'handler', 'resultado', 'erro', 'estado', 'tentativas', 'midia_id', 'midia_mime', 'midia_nome',
            'midia_arquivo', 'midia_erro', 'usuario', 'codigo_contato', 'placa', 'referencia', 'template',
            'parametros', 'destinatario')
# colunas acrescentadas depois da 1ª versão: bancos criados antes ganham a coluna sem perder nada
_COLUNAS_NOVAS = (('nome_perfil', 'TEXT'), ('midia_id', 'TEXT'), ('midia_mime', 'TEXT'), ('midia_nome', 'TEXT'),
                  ('midia_arquivo', 'TEXT'), ('midia_erro', 'TEXT'), ('midia_tentativas', 'INTEGER NOT NULL DEFAULT 0'),
                  ('usuario', 'TEXT'), ('chave_tel', 'TEXT'), ('nome_contato', 'TEXT'), ('codigo_contato', 'TEXT'),
                  ('placa', 'TEXT'), ('referencia', 'TEXT'), ('template', 'TEXT'), ('parametros', 'TEXT'),
                  ('destinatario', 'TEXT'))
# nome do perfil do WhatsApp: o da própria mensagem ou, nas outras linhas (status, envios), o último que esse telefone
# usou ao escrever para o número (índice por telefone)
_NOME = ('COALESCE(nome_perfil, (SELECT n.nome_perfil FROM eventos n WHERE n.telefone = eventos.telefone '
         'AND n.nome_perfil IS NOT NULL ORDER BY n.id DESC LIMIT 1)) AS nome_perfil')
# bots que avisam os envios (POST /interno/envios): o handler da linha 'envio' é o nome do bot
BOTS = ('bot_programacao', 'bot_deslocamento', 'bot_viagem')
_BOTS_SQL = ', '.join(f"'{b}'" for b in BOTS)
# nome no cadastro do ERP (o bot manda no aviso): o da própria linha ou o último que um bot mandou para esse telefone
# (DDD + 8 dígitos); vale também para os status, as mensagens recebidas e as conversas. Na cópia que os bots mandam ao
# número do Operacional, o nome guardado é o do motorista da mensagem: quem recebeu é o Operacional (o motorista sai à
# parte, em motorista_copia)
NOME_OPERACIONAL = 'Operacional (cópia dos bots)'
_NOME_DA_LINHA = "CASE WHEN {t}destinatario = 'operacional' THEN '" + NOME_OPERACIONAL + "' ELSE {t}nome_contato END"
_NOME_CONTATO_SQL = (f"(SELECT {_NOME_DA_LINHA.format(t='n.')} FROM eventos n WHERE n.chave_tel = {{chave}} "
                     "AND (n.nome_contato IS NOT NULL OR n.destinatario = 'operacional') ORDER BY n.id DESC LIMIT 1)")
_NOME_CONTATO = (f"COALESCE({_NOME_DA_LINHA.format(t='')}, {_NOME_CONTATO_SQL.format(chave='eventos.chave_tel')}) "
                 "AS nome_contato, CASE WHEN destinatario = 'operacional' THEN nome_contato END AS motorista_copia")


def _da_conversa(t=''):
    """Mensagens e envios que formam a conversa (mensagem para outro número do app não entra, nem a cópia que os bots
    mandam ao número do Operacional). t = alias da tabela."""
    return (f"{t}categoria IN ('mensagem', 'envio') AND COALESCE({t}resultado, '') <> 'OUTRO_NUMERO' "
            f"AND COALESCE({t}destinatario, '') <> 'operacional'")


def _contato_sql(chave, chave_nome=None, chave_cadastro=None):
    """Colunas telefone, nome_perfil e nome_contato de um contato (chave = expressão SQL da chave_tel): o telefone para
    responder é o último de quem escreveu, como a Meta mandou (sem mensagem, o do último envio); o nome, o último do
    perfil; o do cadastro, o último que um bot mandou."""
    return (f"(SELECT t.telefone FROM eventos t WHERE t.chave_tel = {chave} AND {_da_conversa('t.')} "
            "AND t.telefone IS NOT NULL ORDER BY t.categoria = 'mensagem' DESC, t.id DESC LIMIT 1) AS telefone, "
            f"(SELECT n.nome_perfil FROM eventos n WHERE n.chave_tel = {chave_nome or chave} "
            "AND n.nome_perfil IS NOT NULL ORDER BY n.id DESC LIMIT 1) AS nome_perfil, "
            f"{_NOME_CONTATO_SQL.format(chave=chave_cadastro or chave_nome or chave)} AS nome_contato")


def _agora():
    return datetime.now()


def _iso(d):
    return d.isoformat(timespec='seconds')


class Registro:
    def __init__(self, caminho, retencao_dias=30):
        self.caminho = Path(caminho)
        self.retencao_dias = retencao_dias
        self._pronto = False
        self._lock = threading.Lock()
        self._valores = (0.0, None)  # (quando, valores): a lista dos filtros muda pouco e varre a tabela toda

    def _conectar(self):
        conn = sqlite3.connect(str(self.caminho), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 10000')
        if not self._pronto:
            with self._lock:
                if not self._pronto:
                    self.caminho.parent.mkdir(parents=True, exist_ok=True)
                    conn.execute('PRAGMA journal_mode = WAL')
                    conn.executescript('''
                        CREATE TABLE IF NOT EXISTS eventos (
                            id INTEGER PRIMARY KEY,
                            chave TEXT UNIQUE,
                            quando TEXT NOT NULL,
                            quando_meta TEXT,
                            categoria TEXT NOT NULL,
                            tipo TEXT,
                            origem TEXT,
                            wamid TEXT,
                            contexto TEXT,
                            telefone TEXT,
                            payload TEXT,
                            texto TEXT,
                            handler TEXT,
                            resultado TEXT,
                            erro TEXT,
                            estado TEXT NOT NULL DEFAULT 'ok',
                            tentativas INTEGER NOT NULL DEFAULT 1,
                            atualizado TEXT
                        );
                        CREATE INDEX IF NOT EXISTS ix_eventos_quando ON eventos (quando);
                        CREATE INDEX IF NOT EXISTS ix_eventos_wamid ON eventos (wamid);
                        CREATE TABLE IF NOT EXISTS recusas (minuto TEXT PRIMARY KEY, n INTEGER NOT NULL);
                        CREATE TABLE IF NOT EXISTS conversas (id INTEGER PRIMARY KEY AUTOINCREMENT,
                                                              chave_tel TEXT UNIQUE NOT NULL);
                        CREATE TABLE IF NOT EXISTS perguntas_enviadas (
                            id_pergunta INTEGER PRIMARY KEY,
                            telefone TEXT NOT NULL,
                            nome TEXT,
                            operacao TEXT,
                            cliente TEXT,
                            hora INTEGER NOT NULL,
                            minutos_prazo INTEGER NOT NULL,
                            enviada_em TEXT NOT NULL,
                            wamid TEXT,
                            lembrete_em TEXT,
                            lembrete_wamid TEXT,
                            lembrete_resultado TEXT,
                            lembrete_erro TEXT
                        );
                        CREATE INDEX IF NOT EXISTS ix_perguntas_enviadas_enviada ON perguntas_enviadas (enviada_em);
                        CREATE INDEX IF NOT EXISTS ix_perguntas_enviadas_lembrete ON perguntas_enviadas (lembrete_wamid);
                    ''')
                    existentes = {c[1] for c in conn.execute('PRAGMA table_info(eventos)')}
                    for nome, tipo in _COLUNAS_NOVAS:
                        if nome not in existentes:
                            conn.execute(f'ALTER TABLE eventos ADD COLUMN {nome} {tipo}')
                    if 'chave_tel' not in existentes:  # eventos de antes: telefones da Meta, sempre 55 + DDD + número
                        conn.execute("UPDATE eventos SET chave_tel = substr(telefone, 3, 2) || substr(telefone, -8) "
                                     "WHERE telefone LIKE '55%' AND length(telefone) BETWEEN 12 AND 13 "
                                     "AND COALESCE(resultado, '') <> 'OUTRO_NUMERO'")
                    conn.execute('CREATE INDEX IF NOT EXISTS ix_eventos_telefone ON eventos (telefone)')
                    conn.execute('CREATE INDEX IF NOT EXISTS ix_eventos_chave_tel ON eventos (chave_tel)')
                    conn.commit()
                    self._pronto = True
        return conn

    def _executar(self, sql, params=(), uma=False, todas=False):
        conn = self._conectar()
        try:
            with conn:
                cur = conn.execute(sql, params)
                if uma:
                    return cur.fetchone()
                if todas:
                    return cur.fetchall()
                return cur.rowcount, cur.lastrowid
        finally:
            conn.close()

    # ------------------------------------------------------------ gravação

    def reservar_mensagem(self, msg):
        """Grava a mensagem como 'processando'. Devolve o id da linha se é para tratar agora, ou None se já foi
        tratada (ou está sendo, em outra thread). Uma tentativa anterior com erro (500 para a Meta) volta a valer."""
        agora = _agora()
        chave = f"m:{msg.get('wamid')}" if msg.get('wamid') else None
        n, ultimo_id = self._executar(
            '''INSERT INTO eventos (chave, quando, quando_meta, categoria, tipo, origem, wamid, contexto, telefone,
                                    payload, texto, nome_perfil, midia_id, midia_mime, midia_nome, chave_tel, estado,
                                    atualizado)
               VALUES (?, ?, ?, 'mensagem', ?, 'contato', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'processando', ?)
               ON CONFLICT (chave) DO UPDATE SET estado = 'processando', tentativas = tentativas + 1,
                                                 atualizado = excluded.atualizado, erro = NULL
               WHERE eventos.estado = 'erro' OR (eventos.estado = 'processando' AND eventos.atualizado < ?)''',
            (chave, _iso(agora), msg.get('quando_meta'), msg.get('tipo'), msg.get('wamid'), msg.get('contexto'),
             msg.get('telefone'), msg.get('payload'), msg.get('texto'), msg.get('nome_perfil'), msg.get('midia_id'),
             msg.get('midia_mime'), msg.get('midia_nome'), chave_telefone(msg.get('telefone')) or None, _iso(agora),
             _iso(agora - REPROCESSAR_APOS)))
        if not n:
            return None
        if not chave:  # sem wamid não há como deduplicar: sempre linha nova
            return ultimo_id
        # no caminho do UPDATE (nova tentativa) o lastrowid não vale: busca pela chave
        return self._executar('SELECT id FROM eventos WHERE chave = ?', (chave,), uma=True)['id']

    def liberar_interrompidas(self):
        """Na subida do serviço: nada pode estar sendo tratado ainda, então o que ficou 'processando' (o processo
        caiu ou foi reiniciado no meio) vira 'erro' e a próxima entrega da Meta é tratada."""
        n, _ = self._executar("UPDATE eventos SET estado = 'erro', erro = 'interrompida (serviço reiniciado)', "
                              "atualizado = ? WHERE estado = 'processando'", (_iso(_agora()),))
        return n

    def concluir(self, id_evento, handler, resultado):
        self._executar("UPDATE eventos SET estado = 'ok', handler = ?, resultado = ?, atualizado = ? WHERE id = ?",
                       (handler, str(resultado)[:60] if resultado else None, _iso(_agora()), id_evento))

    def falhou(self, id_evento, handler, erro):
        """A Meta vai tentar de novo (500): a próxima entrega da mesma mensagem é tratada."""
        self._executar("UPDATE eventos SET estado = 'erro', handler = ?, resultado = 'ERRO', erro = ?, atualizado = ? "
                       'WHERE id = ?', (handler, str(erro)[:500], _iso(_agora()), id_evento))

    def mensagem_ignorada(self, msg, motivo):
        """Mensagem que não é deste serviço (ex.: para outro número do app): só registro."""
        chave = f"m:{msg.get('wamid')}" if msg.get('wamid') else None
        self._executar('''INSERT OR IGNORE INTO eventos (chave, quando, quando_meta, categoria, tipo, origem, wamid,
                              contexto, telefone, payload, texto, nome_perfil, resultado)
                          VALUES (?, ?, ?, 'mensagem', ?, 'contato', ?, ?, ?, ?, ?, ?, ?)''',
                       (chave, _iso(_agora()), msg.get('quando_meta'), msg.get('tipo'), msg.get('wamid'),
                        msg.get('contexto'), msg.get('telefone'), msg.get('payload'), msg.get('texto'),
                        msg.get('nome_perfil'), motivo))

    def status(self, st):
        """Status de entrega. Devolve True se é novo (a Meta repete status). Origem = quem enviou a mensagem."""
        chave = f"s:{st.get('wamid')}:{st.get('status')}" if st.get('wamid') else None
        nosso = st.get('nosso_numero', True)
        n, _ = self._executar(
            '''INSERT OR IGNORE INTO eventos (chave, quando, quando_meta, categoria, tipo, origem, wamid, telefone,
                                              erro, resultado, chave_tel)
               VALUES (?, ?, ?, 'status', ?,
                       COALESCE((SELECT handler FROM eventos WHERE categoria = 'envio' AND wamid = ? LIMIT 1),
                                CASE WHEN ? THEN 'outro' ELSE 'outro_numero' END),
                       ?, ?, ?, ?, ?)''',
            (chave, _iso(_agora()), st.get('quando_meta'), st.get('status'), st.get('wamid'),
             1 if nosso else 0, st.get('wamid'), st.get('telefone'), st.get('erro'),
             None if nosso else 'OUTRO_NUMERO', (chave_telefone(st.get('telefone')) or None) if nosso else None))
        return bool(n)

    def outro(self, campo):
        self._executar("INSERT INTO eventos (quando, categoria, tipo, origem) VALUES (?, 'outro', ?, 'meta')",
                       (_iso(_agora()), campo))

    def envio(self, handler, tipo, telefone, wamid=None, texto=None, resultado='ENVIADA', erro=None, usuario=None):
        """Mensagem que este serviço mandou. usuario = quem escreveu no chat do painel. Devolve o id da linha."""
        _, id_evento = self._executar(
            '''INSERT INTO eventos (quando, categoria, tipo, origem, wamid, telefone, texto, handler, resultado, erro,
                                    usuario, chave_tel)
               VALUES (?, 'envio', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (_iso(_agora()), tipo, handler, wamid, telefone, (texto or None) and str(texto)[:1000], handler,
             resultado, (erro or None) and str(erro)[:500], usuario, chave_telefone(telefone) or None))
        return id_evento

    def envio_bot(self, a):
        """Envio que um bot avisou (dicionário já validado pela API). A chave 'b:<id_aviso>' deduplica o aviso
        repetido (o bot tenta de novo se não recebeu a resposta). Se o status da Meta chegou antes do aviso, a linha
        de status ganha a origem agora. Devolve True se é novo."""
        n, _ = self._executar(
            '''INSERT OR IGNORE INTO eventos (chave, quando, categoria, tipo, origem, wamid, telefone, texto, handler,
                                              resultado, erro, chave_tel, nome_contato, codigo_contato, placa,
                                              referencia, template, parametros, destinatario)
               VALUES (?, ?, 'envio', 'template', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (f"b:{a['id_aviso']}", a.get('quando') or _iso(_agora()), a['bot'], a.get('wamid'), a.get('telefone'),
             a.get('texto'), a['bot'], a['resultado'], a.get('erro'), chave_telefone(a.get('telefone')) or None,
             a.get('nome'), a.get('codigo'), a.get('placa'), a.get('referencia'), a.get('template'),
             a.get('parametros'), a.get('destinatario')))
        if n and a.get('wamid'):
            self._executar("UPDATE eventos SET origem = ? WHERE categoria = 'status' AND wamid = ? AND origem = 'outro'",
                           (a['bot'], a['wamid']))
        return bool(n)

    def painel(self, handler, tipo, payload, texto, resultado):
        self._executar('''INSERT INTO eventos (quando, categoria, tipo, origem, payload, texto, handler, resultado)
                          VALUES (?, 'painel', ?, 'painel', ?, ?, ?, ?)''',
                       (_iso(_agora()), tipo, payload, texto, handler, resultado))

    def recusa(self):
        minuto = _agora().strftime('%Y-%m-%dT%H:%M')
        self._executar('INSERT INTO recusas (minuto, n) VALUES (?, 1) ON CONFLICT (minuto) DO UPDATE SET n = n + 1',
                       (minuto,))

    def limpar(self):
        """Apaga o que passou da retenção. Devolve quantos eventos saíram."""
        limite = _agora() - timedelta(days=self.retencao_dias)
        n, _ = self._executar('DELETE FROM eventos WHERE quando < ?', (_iso(limite),))
        self._executar('DELETE FROM recusas WHERE minuto < ?', (limite.strftime('%Y-%m-%dT%H:%M'),))
        self._executar('DELETE FROM perguntas_enviadas WHERE enviada_em < ?', (_iso(limite),))
        self._executar('DELETE FROM conversas WHERE NOT EXISTS '
                       '(SELECT 1 FROM eventos e WHERE e.chave_tel = conversas.chave_tel)')
        return n

    # ------------------------------------------------------------ perguntas enviadas e lembretes (pergunta com prazo)

    def pergunta_enviada(self, id_pergunta, telefone, nome, operacao, cliente, hora, minutos_prazo, wamid):
        """Pergunta que a Meta aceitou: guarda o que o lembrete precisa (o banco só devolve o fim do telefone). Se a
        mesma pergunta for gravada de novo, o lembrete dela (se já houve) continua valendo."""
        self._executar(
            '''INSERT INTO perguntas_enviadas (id_pergunta, telefone, nome, operacao, cliente, hora, minutos_prazo,
                                           enviada_em, wamid)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id_pergunta) DO UPDATE SET telefone = excluded.telefone, nome = excluded.nome,
                   operacao = excluded.operacao, cliente = excluded.cliente, hora = excluded.hora,
                   minutos_prazo = excluded.minutos_prazo, enviada_em = excluded.enviada_em, wamid = excluded.wamid''',
            (int(id_pergunta), telefone, nome, operacao, cliente, int(hora), int(minutos_prazo), _iso(_agora()), wamid))

    def perguntas_sem_lembrete(self, horas, desde):
        """Perguntas das HORAs indicadas enviadas a partir de `desde` (datetime) e ainda sem lembrete:
        {id_pergunta: dict}, com enviada_em como datetime."""
        horas = [int(h) for h in horas]
        if not horas:
            return {}
        marcas = ','.join('?' * len(horas))
        linhas = self._executar(
            f'SELECT id_pergunta, telefone, nome, operacao, cliente, hora, minutos_prazo, enviada_em, wamid '
            f'FROM perguntas_enviadas WHERE lembrete_em IS NULL AND hora IN ({marcas}) AND enviada_em >= ?',
            (*horas, _iso(desde)), todas=True)
        return {l['id_pergunta']: {**dict(l), 'enviada_em': datetime.fromisoformat(l['enviada_em'])} for l in linhas}

    def marcar_lembrete(self, id_pergunta):
        """Reserva o lembrete ANTES de chamar a Meta: True só para quem marcou (nunca sai duas vezes, nem depois de
        reiniciar o serviço; se o envio falhar, não tenta de novo)."""
        n, _ = self._executar("UPDATE perguntas_enviadas SET lembrete_em = ?, lembrete_resultado = 'ENVIANDO' "
                              'WHERE id_pergunta = ? AND lembrete_em IS NULL', (_iso(_agora()), int(id_pergunta)))
        return bool(n)

    def lembrete_enviado(self, id_pergunta, wamid):
        self._executar("UPDATE perguntas_enviadas SET lembrete_wamid = ?, lembrete_resultado = 'ENVIADA' "
                       'WHERE id_pergunta = ?', (wamid, int(id_pergunta)))

    def lembrete_falhou(self, id_pergunta, erro):
        self._executar("UPDATE perguntas_enviadas SET lembrete_resultado = 'FALHA', lembrete_erro = ? "
                       'WHERE id_pergunta = ?', (str(erro)[:500], int(id_pergunta)))

    def wamid_da_pergunta_do_lembrete(self, wamid_lembrete):
        """WAMID da pergunta cujo lembrete tem este WAMID; None se não é um lembrete (ou a pergunta já saiu da
        retenção)."""
        if not wamid_lembrete:
            return None
        l = self._executar('SELECT wamid FROM perguntas_enviadas WHERE lembrete_wamid = ? AND wamid IS NOT NULL',
                           (wamid_lembrete,), uma=True)
        return l['wamid'] if l else None

    # ------------------------------------------------------------ mídia recebida

    def midia(self, id_evento):
        l = self._executar('SELECT id, quando, tipo, midia_id, midia_mime, midia_nome, midia_arquivo, midia_erro, '
                           'midia_tentativas FROM eventos WHERE id = ? AND midia_id IS NOT NULL', (id_evento,), uma=True)
        return dict(l) if l else None

    def midia_baixada(self, id_evento, arquivo):
        self._executar('UPDATE eventos SET midia_arquivo = ?, midia_erro = NULL WHERE id = ?', (arquivo, id_evento))

    def midia_falhou(self, id_evento, erro):
        self._executar('UPDATE eventos SET midia_erro = ?, midia_tentativas = midia_tentativas + 1 WHERE id = ?',
                       (str(erro)[:300], id_evento))

    def midias_pendentes(self, horas=48):
        """Mídia ainda não baixada (o serviço caiu, a Meta falhou...), com tentativas sobrando: ids dos eventos."""
        desde = _iso(_agora() - timedelta(hours=horas))
        return [l['id'] for l in self._executar(
            'SELECT id FROM eventos WHERE midia_id IS NOT NULL AND midia_arquivo IS NULL AND midia_tentativas < ? '
            "AND quando >= ? AND estado <> 'processando' ORDER BY id LIMIT 50", (MIDIA_TENTATIVAS, desde), todas=True)]

    # ------------------------------------------------------------ conversas (chat do painel)

    def _atualizar_conversas(self):
        self._executar(f'INSERT OR IGNORE INTO conversas (chave_tel) SELECT DISTINCT chave_tel FROM eventos '
                       f'WHERE chave_tel IS NOT NULL AND {_da_conversa()}')

    def conversas(self, limite=100):
        """Uma linha por contato (mais recente primeiro): id, telefone (o do contato, para o fim), nome do perfil,
        a última mensagem (recebida ou enviada) e a janela de 24 h para mandar texto livre."""
        self._atualizar_conversas()
        linhas = self._executar(
            f'''SELECT c.id, c.chave_tel, MAX(e.id) AS ultimo_id, COUNT(*) AS total,
                       MAX(CASE WHEN e.categoria = 'mensagem' THEN e.id END) AS ultima_recebida_id,
                       MAX(CASE WHEN e.categoria = 'mensagem' THEN e.quando END) AS ultima_recebida,
                       MAX(CASE WHEN e.categoria = 'envio' AND COALESCE(e.handler, '') NOT IN ({_BOTS_SQL})
                                THEN e.id END) AS ultima_resposta_id,
                       {_contato_sql('c.chave_tel')}
                FROM conversas c JOIN eventos e ON e.chave_tel = c.chave_tel AND {_da_conversa('e.')}
                GROUP BY c.id ORDER BY MAX(e.quando) DESC, MAX(e.id) DESC LIMIT ?''',
            (max(1, min(int(limite), LIMITE_LISTA)),), todas=True)
        ids = [l['ultimo_id'] for l in linhas]
        ultimos = {}
        if ids:
            marcas = ','.join('?' * len(ids))
            ultimos = {l['id']: dict(l) for l in self._executar(
                f'SELECT id, quando, categoria, tipo, texto, handler, resultado, usuario, template, parametros, '
                f'referencia FROM eventos WHERE id IN ({marcas})',
                ids, todas=True)}
        agora = _agora()
        saida = []
        for l in linhas:
            ultima = l['ultima_recebida'] and datetime.fromisoformat(l['ultima_recebida'])
            # esperando a equipe: o contato escreveu por último (mensagem de bot não é resposta)
            esperando = bool(l['ultima_recebida_id'] and (l['ultima_resposta_id'] or 0) < l['ultima_recebida_id'])
            saida.append({'id': l['id'], 'telefone': l['telefone'], 'nome_perfil': l['nome_perfil'],
                          'nome_contato': l['nome_contato'], 'esperando': esperando,
                          'total': l['total'], 'ultima_recebida_id': l['ultima_recebida_id'],
                          'ultima_recebida': l['ultima_recebida'], 'ultimo': ultimos.get(l['ultimo_id']),
                          'janela_ate': _iso(ultima + JANELA_24H) if ultima else None,
                          'janela_aberta': bool(ultima and agora < ultima + JANELA_24H)})
        return saida

    def _contato(self, chave_tel):
        l = self._executar(f'SELECT {_contato_sql("?", "?", "?")}', (chave_tel, chave_tel, chave_tel), uma=True)
        return {'telefone': l['telefone'], 'nome_perfil': l['nome_perfil'], 'nome_contato': l['nome_contato']}

    def conversa(self, id_conversa, limite=LIMITE_CONVERSA):
        """A conversa toda (mais antigos primeiro): mensagens, envios e status (inclusive os das mensagens dos bots,
        que só aparecem por status). None se a conversa não existe mais."""
        c = self._executar('SELECT id, chave_tel FROM conversas WHERE id = ?', (id_conversa,), uma=True)
        if not c:
            return None
        eventos = self._executar(
            f"SELECT {', '.join(_COLUNAS)}, nome_perfil, {_NOME_CONTATO} FROM eventos WHERE chave_tel = ? "
            "AND categoria IN ('mensagem', 'envio', 'status') AND COALESCE(resultado, '') <> 'OUTRO_NUMERO' "
            "AND COALESCE(destinatario, '') <> 'operacional' ORDER BY id DESC LIMIT ?", (c['chave_tel'], max(1, min(int(limite), LIMITE_LISTA))), todas=True)
        ultima = self._executar("SELECT MAX(quando) AS q FROM eventos WHERE chave_tel = ? AND categoria = 'mensagem' "
                                "AND COALESCE(resultado, '') <> 'OUTRO_NUMERO'", (c['chave_tel'],), uma=True)['q']
        ultima_dt = ultima and datetime.fromisoformat(ultima)
        return {'id': c['id'], **self._contato(c['chave_tel']), 'eventos': [dict(l) for l in reversed(eventos)],
                'ultima_recebida': ultima, 'janela_ate': _iso(ultima_dt + JANELA_24H) if ultima_dt else None,
                'janela_aberta': bool(ultima_dt and _agora() < ultima_dt + JANELA_24H)}

    # ------------------------------------------------------------ leitura (API interna)

    def resumo(self, horas=24):
        desde = _agora() - timedelta(hours=horas)
        d = _iso(desde)
        ultimo = self._executar("SELECT quando, categoria, tipo FROM eventos WHERE categoria IN ('mensagem', 'status') "
                                'ORDER BY id DESC LIMIT 1', uma=True)
        ultima_msg = self._executar("SELECT quando FROM eventos WHERE categoria = 'mensagem' ORDER BY id DESC LIMIT 1",
                                    uma=True)
        contagem = self._executar(
            f'''SELECT
                 SUM(categoria = 'mensagem') AS mensagens,
                 SUM(categoria = 'mensagem' AND resultado = 'CAIXA_ENTRADA') AS caixa_entrada,
                 SUM(categoria = 'mensagem' AND estado = 'erro') AS erros_tratamento,
                 SUM(categoria = 'status') AS status,
                 SUM(categoria = 'status' AND tipo = 'failed') AS falhas_entrega,
                 SUM(categoria = 'envio') AS envios,
                 SUM(categoria = 'envio' AND resultado <> 'ENVIADA'
                     AND COALESCE(handler, '') NOT IN ({_BOTS_SQL})) AS falhas_envio,
                 SUM(categoria = 'envio' AND resultado <> 'ENVIADA'
                     AND COALESCE(handler, '') IN ({_BOTS_SQL})) AS falhas_bots
               FROM eventos WHERE quando >= ?''', (d,), uma=True)
        recusas = self._executar('SELECT COALESCE(SUM(n), 0) AS n FROM recusas WHERE minuto >= ?',
                                 (desde.strftime('%Y-%m-%dT%H:%M'),), uma=True)['n']
        return {'horas': horas, 'ultimo_evento': dict(ultimo) if ultimo else None,
                'ultima_mensagem': ultima_msg['quando'] if ultima_msg else None,
                **{k: int(contagem[k] or 0) for k in contagem.keys()}, 'assinaturas_recusadas': int(recusas),
                'retencao_dias': self.retencao_dias}

    def listar(self, categoria=None, tipo=None, handler=None, desde=None, ate=None, telefone_final=None,
               antes_id=None, limite=100):
        """Filtros: categoria, tipo, handler ('caixa' = sem tratador), desde/ate (AAAA-MM-DD, inclusive),
        telefone_final (últimos dígitos), antes_id (paginação). Mais novos primeiro."""
        where, params = [], []
        if categoria:
            where.append('categoria = ?')
            params.append(categoria)
        if tipo:
            where.append('tipo = ?')
            params.append(tipo)
        if handler == 'caixa':
            where.append("resultado = 'CAIXA_ENTRADA'")
        elif handler:
            where.append('handler = ?')
            params.append(handler)
        if desde:
            where.append('quando >= ?')
            params.append(desde)
        if ate:
            where.append('quando < ?')
            params.append(_iso(datetime.fromisoformat(ate) + timedelta(days=1)))
        if telefone_final:
            where.append("telefone LIKE ? ESCAPE '\\'")
            params.append('%' + telefone_final)
        if antes_id:
            where.append('id < ?')
            params.append(int(antes_id))
        sql = (f"SELECT {', '.join(_COLUNAS)}, {_NOME}, {_NOME_CONTATO} FROM eventos" + (' WHERE ' + ' AND '.join(where) if where else '')
               + ' ORDER BY id DESC LIMIT ?')
        params.append(max(1, min(int(limite), LIMITE_LISTA)))
        return [dict(l) for l in self._executar(sql, params, todas=True)]

    def valores(self, cache_s=300):
        """Valores distintos para os filtros da tela (categorias, tipos, handlers), guardados por 5 min."""
        quando, guardado = self._valores
        if guardado is not None and time.monotonic() - quando < cache_s:
            return guardado
        linhas = self._executar('SELECT DISTINCT categoria, tipo, handler FROM eventos', todas=True)
        guardado = {'categorias': sorted({l['categoria'] for l in linhas if l['categoria']}),
                    'tipos': sorted({l['tipo'] for l in linhas if l['tipo']}),
                    'handlers': sorted({l['handler'] for l in linhas if l['handler']})}
        self._valores = (time.monotonic(), guardado)
        return guardado
