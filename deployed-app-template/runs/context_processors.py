"""Template context processors.

``workflow_name`` is published from settings so the base layout can
render the brand without every view passing it explicitly.
"""

from django.conf import settings


def workflow_name(request):
    return {"workflow_name": getattr(settings, "WORKFLOW_NAME", "Workflow")}
