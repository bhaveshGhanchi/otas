import os


UASAM_API = os.getenv("UASAM_API_URL", "http://host.docker.internal:8000").rstrip("/")

USER_AGENT_AUTHENTICATE_API = (
    UASAM_API + "/api/agent/v1/user/authenticate/"
)
USER_PROJECT_AUTHENTICATE_API = UASAM_API + "/api/project/v1/authenticate/"
AGENT_RUN_DETAIL_API = UASAM_API + "/api/agent/v1/run/{run_id}/detail/"