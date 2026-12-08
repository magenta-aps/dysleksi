# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0

from django.http import HttpResponse
from django.urls import URLPattern, URLResolver, path

from dysleksi.views import (
    AssignmentDetailView,
    AssignmentPartResultsView,
    AssignmentResultListView,
    AssignmentResultsFlagView,
    AssignmentResultsView,
    AssignmentView,
    ClassDetailView,
    ClassListView,
    ClientErrorLogView,
    ConsentConfirm,
    ConsentDone,
    ConsentStart,
    DyslexiaTestAssignmentListView,
    MessageStorageView,
    PartResponseView,
    QuestionResponseAnswerSoundDetail,
    QuestionResponseUpdateView,
    RootView,
    Select2CPRSearchView,
    StartAssignmentView,
    StartDyslexiaTestView,
    StatsView,
    StudentDetailView,
    TestAssignmentListView,
    TestResponseView,
    WindowLockView,
)

app_name = "dysleksi"

urlpatterns: list[URLResolver | URLPattern] = [
    path("", RootView.as_view(), name="root"),
    path("ping", lambda r: HttpResponse(status=204), name="ping"),
    path("client-error/", ClientErrorLogView.as_view(), name="client_error_log"),
    path(
        "assignment/setup/",
        StartAssignmentView.as_view(),
        name="start_room",
    ),
    path(
        "assignment/dyslexia/",
        DyslexiaTestAssignmentListView.as_view(),
        name="dyslexia_assignment_list",
    ),
    path(
        "assignment/dyslexia/create/",
        StartDyslexiaTestView.as_view(),
        name="start_dyslexia_test",
    ),
    path("assignment/<int:pk>/", AssignmentView.as_view(), name="room"),
    path(
        "assignment/<int:pk>/window-lock/",
        WindowLockView.as_view(),
        name="window_lock",
    ),
    path(
        "assignment/<int:pk>/messages/",
        MessageStorageView.as_view(),
        name="store_message",
    ),
    path(
        "assignment/<int:pk>/detail/",
        AssignmentDetailView.as_view(),
        name="assignment_detail",
    ),
    path("admin/classes/", ClassListView.as_view(), name="class_list"),
    path("admin/classes/<int:pk>/", ClassDetailView.as_view(), name="class_detail"),
    path(
        "admin/students/<int:pk>/", StudentDetailView.as_view(), name="student_detail"
    ),
    path(
        "admin/classes/<int:class_pk>/test-assignments/",
        TestAssignmentListView.as_view(),
        name="class_assignment_list",
    ),
    path("admin/stats/", StatsView.as_view(), name="stats"),
    path(
        "assignment/results/",
        AssignmentResultListView.as_view(),
        name="test_assignment_result_list",
    ),
    path(
        "assignment/<int:pk>/result/",
        AssignmentResultsView.as_view(),
        name="test_assignment_results",
    ),
    path(
        "testresponse/<int:pk>/flag/",
        AssignmentResultsFlagView.as_view(),
        name="test_response_flag",
    ),
    path(
        "assignment/<int:assignment_pk>/<int:testpart_pk>/result/",
        AssignmentPartResultsView.as_view(),
        name="test_assignment_part_results",
    ),
    path(
        "assignment/<int:assignment_pk>/result/<int:response_pk>/",
        TestResponseView.as_view(),
        name="test_assignment_student_results",
    ),
    path(
        "assignment/<int:assignment_pk>/<int:testpart_pk>/<int:testresponse_pk>/",
        PartResponseView.as_view(),
        name="test_assignment_part_result",
    ),
    path(
        "answer/update/",
        QuestionResponseUpdateView.as_view(),
        name="question_response_update",
    ),
    path(
        "answer/<int:pk>",
        QuestionResponseAnswerSoundDetail.as_view(),
        name="question_response_answer_sound_detail",
    ),
    path(
        "consent/start/<str:pk>/",
        ConsentStart.as_view(),
        name="consent_start",
    ),
    path(
        "consent/confirm/<str:pk>/",
        ConsentConfirm.as_view(),
        name="consent_confirm",
    ),
    path(
        "consent/done/<int:pk>/",
        ConsentDone.as_view(),
        name="consent_done",
    ),
    path(
        "select2/cpr/",
        Select2CPRSearchView.as_view(),
        name="select2_cpr_search",
    ),
]
