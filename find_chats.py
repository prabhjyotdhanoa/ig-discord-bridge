import sys
from bridge import HERE, instagram_login, load_dotenv

load_dotenv(HERE / ".env")
search = " ".join(sys.argv[1:]).lower()
cl = instagram_login()

for t in cl.direct_threads(amount=100) + cl.direct_pending_inbox(amount=20):
    names = ", ".join(u.username or "?" for u in t.users)
    line = f"IG_THREAD_ID={t.id}  url_id={t.pk}  {t.thread_title}  [{names}]"
    if search in line.lower():
        print(line)