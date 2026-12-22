from django.urls import path

from permapress_api.auto_publish.site_migration.views import MigrationApprovalView
from permapress_api.auto_publish.site_migration.views import MigrationApproveView
from permapress_api.auto_publish.site_migration.views import MigrationCancelView
from permapress_api.auto_publish.site_migration.views import MigrationCandidatesView
from permapress_api.auto_publish.site_migration.views import MigrationDetailView
from permapress_api.auto_publish.site_migration.views import MigrationListView
from permapress_api.auto_publish.site_migration.views import MigrationPauseView
from permapress_api.auto_publish.site_migration.views import MigrationResumeView
from permapress_api.auto_publish.site_migration.views import MigrationSampleView
from permapress_api.auto_publish.site_migration.views import MigrationSelectionView
from permapress_api.auto_publish.site_migration.views import MigrationSourcesView
from permapress_api.auto_publish.site_migration.views import MigrationTestsView
from permapress_api.auto_publish.site_migration.views import MigrationTestView
from permapress_api.auto_publish.site_migration.views import MigrationVerifyView

urlpatterns = [
    path("api/migrations", MigrationListView.as_view(), name="migrations"),
    path(
        "api/migrations/<int:migration_id>",
        MigrationDetailView.as_view(),
        name="migrations-detail",
    ),
    path(
        "api/migrations/<int:migration_id>/verify",
        MigrationVerifyView.as_view(),
        name="migrations-verify",
    ),
    path(
        "api/migrations/<int:migration_id>/candidates",
        MigrationCandidatesView.as_view(),
        name="migrations-candidates",
    ),
    path(
        "api/migrations/<int:migration_id>/sources",
        MigrationSourcesView.as_view(),
        name="migrations-sources",
    ),
    path(
        "api/migrations/<int:migration_id>/test",
        MigrationTestView.as_view(),
        name="migrations-test",
    ),
    path(
        "api/migrations/<int:migration_id>/sample",
        MigrationSampleView.as_view(),
        name="migrations-sample",
    ),
    path(
        "api/migrations/<int:migration_id>/tests",
        MigrationTestsView.as_view(),
        name="migrations-tests",
    ),
    path(
        "api/migrations/<int:migration_id>/selection",
        MigrationSelectionView.as_view(),
        name="migrations-selection",
    ),
    path(
        "api/migrations/<int:migration_id>/approval",
        MigrationApprovalView.as_view(),
        name="migrations-approval",
    ),
    path(
        "api/migrations/<int:migration_id>/approve",
        MigrationApproveView.as_view(),
        name="migrations-approve",
    ),
    path(
        "api/migrations/<int:migration_id>/pause",
        MigrationPauseView.as_view(),
        name="migrations-pause",
    ),
    path(
        "api/migrations/<int:migration_id>/resume",
        MigrationResumeView.as_view(),
        name="migrations-resume",
    ),
    path(
        "api/migrations/<int:migration_id>/cancel",
        MigrationCancelView.as_view(),
        name="migrations-cancel",
    ),
]
