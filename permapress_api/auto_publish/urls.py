from django.urls import path

from permapress_api.auto_publish.feed_link_views import FeedLinkCheckView
from permapress_api.auto_publish.feed_link_views import FeedLinksView
from permapress_api.auto_publish.feed_link_views import FeedLinkView
from permapress_api.auto_publish.views import FeedAutomationConfirmView
from permapress_api.auto_publish.views import FeedAutomationPrepareView
from permapress_api.auto_publish.views import FeedAutomationRevokeView
from permapress_api.auto_publish.views import FeedAutomationStatusView
from permapress_api.auto_publish.views import FeedPipelineAuthorsView
from permapress_api.auto_publish.views import FeedPipelineCheckView
from permapress_api.auto_publish.views import FeedPipelineDetailView
from permapress_api.auto_publish.views import FeedPipelineListView
from permapress_api.auto_publish.views import FeedPipelineReleaseView
from permapress_api.auto_publish.views import FeedPipelineTestView
from permapress_api.auto_publish.views import FeedPreviewView
from permapress_api.auto_publish.views import FeedResolveMediaView
from permapress_api.auto_publish.views import FeedResolveView
from permapress_api.auto_publish.views import FeedRunCancelView
from permapress_api.auto_publish.views import FeedRunRetryView
from permapress_api.auto_publish.views import FeedRunsView
from permapress_api.auto_publish.views import FeedUpdateLeaveView
from permapress_api.auto_publish.views import FeedUpdatePublishView
from permapress_api.auto_publish.views import FeedUpdatesView
from permapress_api.auto_publish.views import FetchTextView
from permapress_api.auto_publish.views import KeysToRemoveView
from permapress_api.auto_publish.views import KeyToRemoveCheckView
from permapress_api.auto_publish.views import ManagedAccountView
from permapress_api.auto_publish.views import NotificationsView
from permapress_api.auto_publish.views import PortfolioImagesView
from permapress_api.auto_publish.views import PortfolioResolveView
from permapress_api.auto_publish.views import SupportAccessView
from permapress_api.auto_publish.views import SupportRequestCurrentView
from permapress_api.auto_publish.views import SupportRequestReportView
from permapress_api.auto_publish.views import SupportRequestSeenView
from permapress_api.auto_publish.views import SupportSessionView

urlpatterns = [
    path(
        "api/auto-publish/pipelines",
        FeedPipelineListView.as_view(),
        name="feed-pipeline-list",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/runs",
        FeedRunsView.as_view(),
        name="feed-pipeline-runs",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/runs/<str:run_id>/retry",
        FeedRunRetryView.as_view(),
        name="feed-pipeline-run-retry",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/runs/<str:run_id>/cancel",
        FeedRunCancelView.as_view(),
        name="feed-pipeline-run-cancel",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/updates",
        FeedUpdatesView.as_view(),
        name="feed-pipeline-updates",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/updates/<str:update_id>/publish",
        FeedUpdatePublishView.as_view(),
        name="feed-pipeline-update-publish",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/updates/<str:update_id>/leave",
        FeedUpdateLeaveView.as_view(),
        name="feed-pipeline-update-leave",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/release",
        FeedPipelineReleaseView.as_view(),
        name="feed-pipeline-release",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/check",
        FeedPipelineCheckView.as_view(),
        name="feed-pipeline-check",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/authors",
        FeedPipelineAuthorsView.as_view(),
        name="feed-pipeline-authors",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>/test",
        FeedPipelineTestView.as_view(),
        name="feed-pipeline-test",
    ),
    path(
        "api/auto-publish/pipelines/<str:pipeline_id>",
        FeedPipelineDetailView.as_view(),
        name="feed-pipeline-detail",
    ),
    path("api/auto-publish/links", FeedLinksView.as_view(), name="feed-links"),
    path(
        "api/auto-publish/links/<int:link_id>",
        FeedLinkView.as_view(),
        name="feed-link",
    ),
    path(
        "api/auto-publish/links/<int:link_id>/check",
        FeedLinkCheckView.as_view(),
        name="feed-link-check",
    ),
    path("api/auto-publish/preview", FeedPreviewView.as_view(), name="feed-preview"),
    path("api/auto-publish/resolve", FeedResolveView.as_view(), name="feed-resolve"),
    path(
        "api/auto-publish/resolve-media/<str:token>",
        FeedResolveMediaView.as_view(),
        name="feed-resolve-media",
    ),
    path("api/fetch-text", FetchTextView.as_view(), name="fetch-text"),
    path(
        "api/portfolio/resolve",
        PortfolioResolveView.as_view(),
        name="portfolio-resolve",
    ),
    path(
        "api/portfolio/images",
        PortfolioImagesView.as_view(),
        name="portfolio-images",
    ),
    path(
        "api/auto-publish/keys-to-remove",
        KeysToRemoveView.as_view(),
        name="keys-to-remove",
    ),
    path(
        "api/auto-publish/keys-to-remove/<int:removal_id>/check",
        KeyToRemoveCheckView.as_view(),
        name="key-to-remove-check",
    ),
    path(
        "api/auto-publish/automation",
        FeedAutomationStatusView.as_view(),
        name="feed-automation-status",
    ),
    path(
        "api/auto-publish/automation/prepare",
        FeedAutomationPrepareView.as_view(),
        name="feed-automation-prepare",
    ),
    path(
        "api/auto-publish/automation/confirm",
        FeedAutomationConfirmView.as_view(),
        name="feed-automation-confirm",
    ),
    path(
        "api/auto-publish/automation/revoke",
        FeedAutomationRevokeView.as_view(),
        name="feed-automation-revoke",
    ),
    path(
        "api/notifications",
        NotificationsView.as_view(),
        name="notifications",
    ),
    path(
        "api/auto-publish/support-access",
        SupportAccessView.as_view(),
        name="support-access",
    ),
    path(
        "api/auto-publish/support/session",
        SupportSessionView.as_view(),
        name="support-session",
    ),
    path(
        "api/auto-publish/managed-account",
        ManagedAccountView.as_view(),
        name="managed-account",
    ),
    path(
        "api/support-requests/current",
        SupportRequestCurrentView.as_view(),
        name="support-request-current",
    ),
    path(
        "api/support-requests/<str:request_id>/seen",
        SupportRequestSeenView.as_view(),
        name="support-request-seen",
    ),
    path(
        "api/support-requests/<str:request_id>/report",
        SupportRequestReportView.as_view(),
        name="support-request-report",
    ),
]
