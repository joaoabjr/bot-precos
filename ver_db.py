import sqlite3

db = sqlite3.connect("precos.db")
tabelas = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]

for tabela in tabelas:
    print(f"\n== {tabela} ==")
    cursor = db.execute(f"SELECT * FROM {tabela}")
    print(" | ".join(col[0] for col in cursor.description))
    linhas = cursor.fetchall()
    for linha in linhas:
        print(" | ".join(str(v) for v in linha))
    if not linhas:
        print("(vazia)")

db.close()