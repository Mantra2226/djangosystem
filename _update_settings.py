with open('djangosystem/settings.py', 'r', encoding='utf-8') as f:
    content = f.read()

lines_to_add = """
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "login"
"""

norm_content = content.replace('\r\n', '\n')
if 'LOGIN_URL' not in norm_content:
    norm_content = norm_content.rstrip() + '\n' + lines_to_add

with open('djangosystem/settings.py', 'w', encoding='utf-8', newline='\r\n') as f:
    f.write(norm_content)

print('Updated djangosystem/settings.py successfully!')
