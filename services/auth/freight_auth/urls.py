from freight_platform.health import ShutdownState, health_urlpatterns

shutdown = ShutdownState()
urlpatterns = health_urlpatterns(shutdown)
