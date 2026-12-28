import os

from django.core.wsgi import get_wsgi_application

from .keys import active_issuer

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "freight_auth.settings")
application = get_wsgi_application()
active_issuer()
