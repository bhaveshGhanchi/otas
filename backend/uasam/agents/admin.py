from django.contrib import admin
from .models import Agent, AgentHandoff, AgentKey, AgentRun, AgentSession


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    pass


@admin.register(AgentKey)
class AgentKeyAdmin(admin.ModelAdmin):
    pass


@admin.register(AgentSession)
class AgentSessionAdmin(admin.ModelAdmin):
    pass


@admin.register(AgentRun)
class AgentRunAdmin(admin.ModelAdmin):
    pass


@admin.register(AgentHandoff)
class AgentHandoffAdmin(admin.ModelAdmin):
    pass