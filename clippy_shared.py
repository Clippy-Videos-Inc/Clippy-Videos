"""
clippy_shared.py -- lógica compartilhada entre app.py e studio.py.

Por que esse arquivo existe: app.py e studio.py são dois processos Flask
separados, e por muito tempo cada um tinha sua PRÓPRIA cópia das mesmas
funções (hash de senha, categorias, chave secreta, migração de colunas).
Toda vez que uma cópia era corrigida e a outra esquecida, surgia um bug
novo -- foi exatamente assim que a maioria das regressões da correção de
segurança de novembro/2026 aconteceu (ex.: a secret_key do Flask ficou
desatualizada só no studio.py). Esse módulo existe pra isso não poder
mais acontecer: qualquer coisa que os dois processos precisam fazer do
MESMO jeito mora aqui, e cada arquivo importa em vez de reimplementar.

app.py e studio.py continuam sendo dois processos Flask separados (isso
não muda) -- só a lógica comum passa a ter uma única fonte de verdade.
"""
import os
import sqlite3
import secrets
import bcrypt


# =====================================================================
# Categorias de vídeo
# =====================================================================
# Lista única usada tanto no upload (Studio) quanto na navegação/busca
# (site principal). Pra adicionar uma categoria nova, só mexe aqui.
CATEGORIAS = [
    'Jogos', 'Música', 'Educação', 'Entretenimento', 'Esportes',
    'Notícias', 'Tecnologia', 'Vlogs', 'Humor', 'Ciência', 'Outros',
]


# =====================================================================
# Segredos em arquivo (secret_key do Flask, segredo do Go)
# =====================================================================
def _project_root():
    # Diretório deste próprio arquivo -- como clippy_shared.py mora na
    # mesma pasta que app.py e studio.py, isso resolve pro mesmo lugar
    # pros dois processos, sempre, sem depender de qual dos dois rodou
    # primeiro ou de onde cada um foi iniciado.
    return os.path.dirname(os.path.abspath(__file__))


def get_or_create_secret(path, generator=None):
    """Lê um segredo gravado em 'path', criando o arquivo com um valor
    aleatório na primeira vez que alguém (app.py OU studio.py, o que
    rodar primeiro) chamar isso. Um jeito só de fazer isso, em vez de
    cada arquivo ter sua própria cópia da mesma lógica -- já aconteceu
    de uma cópia ficar pra trás (a secret_key do Flask no studio.py)."""
    if generator is None:
        generator = lambda: secrets.token_hex(32)
    if not os.path.exists(path):
        with open(path, 'w', encoding='utf-8') as f:
            f.write(generator())
    with open(path, 'r', encoding='utf-8') as f:
        return f.read().strip()


def get_flask_secret_key():
    """A secret_key do Flask, compartilhada entre app.py e studio.py --
    os dois PRECISAM usar o mesmo valor, senão um não reconhece o cookie
    de sessão assinado pelo outro (foi exatamente isso que quebrou o
    login do Studio na correção de segurança de novembro/2026)."""
    path = os.environ.get(
        'CLIPPY_FLASK_SECRET_PATH',
        os.path.join(_project_root(), 'flask_secret_key.txt'),
    )
    return get_or_create_secret(path)


def get_go_shared_secret():
    """Segredo compartilhado com os serviços em Go (chat ao vivo e
    notificações) -- mesma ideia da secret_key acima, só que entre os
    processos Flask e os serviços Go em vez de entre os dois Flask."""
    path = os.environ.get(
        'CLIPPY_GO_SHARED_SECRET_PATH',
        os.path.join(_project_root(), 'go_shared_secret.txt'),
    )
    return get_or_create_secret(path)


# =====================================================================
# Senhas: hash com bcrypt
# =====================================================================
# users.password e channels.password ficam sempre em hash bcrypt (mesma
# lib que o auth_server.py já usava). check_password aceita os dois
# formatos: se bater um hash bcrypt, ótimo; se não for um hash bcrypt,
# cai pro comparativo antigo como fallback -- e quem chama o check
# (login, verify_channel_password) aproveita pra re-salvar a senha já
# hasheada (self-heal automático, sem precisar rodar nenhuma migração
# em lote à parte).

def _parece_hash_bcrypt(valor):
    if not valor or not isinstance(valor, str):
        return False
    return valor.startswith('$2a$') or valor.startswith('$2b$') or valor.startswith('$2y$')


def _senha_bytes_bcrypt(senha):
    """bcrypt só aceita até 72 bytes e a lib (bcrypt>=4) dá ValueError pra
    senha maior em vez de truncar sozinha -- então truncamos aqui, SEMPRE
    do mesmo jeito (hash e checagem), senão uma senha "longa" (inclusive
    uma senha normal cheia de acento -- ç/ã/õ/é ocupam mais de 1 byte em
    UTF-8 cada) nunca mais bate com o hash dela mesma. Corta em bytes, não
    em caracteres -- não precisa decodificar de volta, o bcrypt trabalha
    direto com bytes. (Causa real da regressão "senha do canal inválida"
    de novembro/2026.)"""
    return senha.encode('utf-8')[:72]


def hash_password(senha_pura):
    return bcrypt.hashpw(_senha_bytes_bcrypt(senha_pura), bcrypt.gensalt()).decode('utf-8')


def check_password(senha_digitada, senha_salva):
    """Retorna (confere: bool, precisa_rehash: bool). Nunca estoura exceção
    mesmo se senha_digitada vier None/vazia (ex.: campo não enviado no
    formulário) -- nesse caso só dá "não confere", igual uma senha errada."""
    if not senha_salva or not senha_digitada:
        return False, False
    if _parece_hash_bcrypt(senha_salva):
        try:
            ok = bcrypt.checkpw(_senha_bytes_bcrypt(senha_digitada), senha_salva.encode('utf-8'))
        except (ValueError, TypeError, AttributeError) as e:
            if os.environ.get('CLIPPY_DEBUG_SENHA') == '1':
                print(f"[DEBUG SENHA] bcrypt.checkpw lançou {type(e).__name__}: {e}")
            ok = False
        return ok, False
    # Legado: senha antiga em texto puro. Compara direto; se bater, quem
    # chamou deve re-salvar já hasheada (precisa_rehash=True).
    return senha_digitada == senha_salva, (senha_digitada == senha_salva)


def verify_channel_password(senha_digitada, senha_salva, username=None, rehash_fn=None):
    """Confere a senha do canal (bcrypt, com fallback/self-heal pra texto
    puro legado). Se 'username' e 'rehash_fn' forem passados e a senha
    salva ainda estiver em texto puro, rehash_fn(username, senha_digitada)
    é chamado depois de confirmar que bateu -- rehash_fn fica a cargo de
    quem chama (app.py/studio.py) porque só ele sabe gravar no banco do
    jeito que o resto do arquivo espera; este módulo não toca no banco."""
    ok, precisa_rehash = check_password(senha_digitada, senha_salva)
    if ok and precisa_rehash and username and rehash_fn:
        rehash_fn(username, senha_digitada)
    if os.environ.get('CLIPPY_DEBUG_SENHA') == '1':
        # DEBUG TEMPORÁRIO -- nunca imprime a senha nem o hash inteiro, só
        # o suficiente pra descobrir onde a comparação está falhando.
        print(
            f"[DEBUG SENHA CANAL] username={username!r} "
            f"senha_digitada_len={len(senha_digitada) if senha_digitada else 0} "
            f"senha_salva_vazia={not bool(senha_salva)} "
            f"parece_hash_bcrypt={_parece_hash_bcrypt(senha_salva)} "
            f"senha_salva_prefixo={senha_salva[:7] if senha_salva else None!r} "
            f"senha_salva_len={len(senha_salva) if senha_salva else 0} "
            f"resultado_ok={ok} precisa_rehash={precisa_rehash}"
        )
    return ok


# =====================================================================
# Migração de schema (colunas novas)
# =====================================================================
def garantir_colunas_novas(get_db):
    """Adiciona colunas novas em bancos que já existiam antes delas serem
    criadas (banco compartilhado entre app.py e studio.py). Seguro rodar
    sempre -- se a coluna já existe, só ignora o erro. Recebe get_db() de
    quem chamar, porque cada processo abre a conexão do seu jeito, mas o
    schema que ela garante é o mesmo nos dois."""
    conn = get_db()
    c = conn.cursor()
    for tabela, coluna, tipo in [
        ("channels", "banner_path", "TEXT"),
        ("videos", "cards", "TEXT DEFAULT '[]'"),
        ("videos", "is_360", "INTEGER DEFAULT 0"),
        ("videos", "categoria", "TEXT DEFAULT ''"),
    ]:
        try:
            c.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    conn.close()
