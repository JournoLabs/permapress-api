from django.urls import path

from permapress_api.auto_publish import support_views

app_name = "support"

urlpatterns = [
    path("open/<int:pipeline_id>/", support_views.open_pipeline, name="open-pipeline"),
    path("new/<str:wallet>/", support_views.new_pipeline, name="new-pipeline"),
]
