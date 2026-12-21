"""Voice Companion. Discovery and parameter introspection do not open a workspace."""


class Companion:
    @staticmethod
    def fields():
        from .settings import fields
        return fields()

    @staticmethod
    async def open(host, *, options, identity):
        from .runtime import CompanionRuntime
        return CompanionRuntime(host, options, identity)

    @staticmethod
    def manage(operation, data, *, options, identity):
        from .management import execute
        return execute(operation, data, options=options, identity=identity)

    @staticmethod
    def panel(*, options, identity):
        from .panel import CompanionPanel
        return CompanionPanel(options, identity)
