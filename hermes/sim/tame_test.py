import sys, importlib.util
sys.stdout.reconfigure(encoding="utf-8")
p=r"C:\Users\you\AppData\Local\hermes\profiles\sewa\plugins\sewa-leads\__init__.py"
spec=importlib.util.spec_from_file_location("sl",p); s=importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
T=s._tame_emoji
for a,e in [("wah 6,5 agak jauh kak 😅 aku bisa bantu",["7jt 👍"]),("sama-sama kak 🙏 kabarin aja",["ok 👌"]),("sama2 kak 🙏",["ok 👌"]),("oke kak 👍 siap 😊",[]),("sama2 kak 🙏 kabarin",["oke","halo 🙏"]),("halo 😊\n\nmau tanya?",[])]:
    print(repr(T(a,e)))
