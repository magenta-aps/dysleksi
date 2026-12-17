# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
import csv
import json
import logging
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import timedelta
from functools import cached_property, partial
from math import ceil
from typing import Any, Callable, Dict, List, Set, Tuple

from audit.view_mixins import DetailViewLogMixin, ListViewLogMixin
from django.conf import settings
from django.contrib.auth import logout
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import (
    Aggregate,
    Avg,
    CharField,
    Count,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    Q,
    QuerySet,
    Sum,
    Value,
)
from django.db.models.expressions import BaseExpression, OuterRef, Subquery, Window
from django.db.models.functions import Cast, Coalesce, Length, Replace, RowNumber
from django.http.response import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.functional import Promise
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import (
    CreateView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
)
from django.views.generic.detail import SingleObjectMixin
from django_select2.views import AutoResponseView
from django_stubs_ext import StrOrPromise
from django_tables2 import Column, SingleTableMixin, SingleTableView
from login.view_mixins import GroupRequiredMixin, LoginRequiredMixin
from openpyxl import Workbook
from weasyprint import HTML

from dysleksi.forms import (
    ConsentForm,
    StartDyslexiaTestForm,
    StartRoomForm,
    StatsFilterForm,
)
from dysleksi.mixins import CPRLookupMixin, CPRPerson
from dysleksi.models import (
    GRADES,
    PARENTS_OR_GUARDIANS,
    PARTIAL_SCORE,
    READING_SUPERVISORS,
    TEACHERS,
    TEST_LEADERS,
    TEST_PERIODS,
    Class,
    ConsentRequest,
    ConsentResponse,
    Correctness,
    CorrectnessCategory,
    Gender,
    HandledEvent,
    Institution,
    Message,
    PartResponse,
    PartResponseQuerySet,
)
from dysleksi.models import PermissionsMixin as ModelPermissionsMixin
from dysleksi.models import (
    PossibleAnswer,
    QuestionResponse,
    QuestionType,
    ReadingSpeedCategory,
    Student,
    Test,
    TestAssignment,
    TestAssignmentStatus,
    TestPart,
    TestQuestion,
    TestResponse,
    TestResponseQuerySet,
    TestType,
    User,
    test_package_name,
)
from dysleksi.tables import (
    AnswerByTimeResultsTable,
    AnswerTimeTable,
    ClassStudentTable,
    ClassTable,
    DyslexiaTestAssignmentResultTable,
    DyslexiaTestAssignmentTable,
    EmptyColumn,
    PartResultTable,
    PercentageColumn,
    QuestionResponsesTable,
    ReadingWordCountResultsTable,
    ReadingWordLengthResultsTable,
    StatsTable,
    StudentTestResponseTable,
    StudentTestResultsColumn,
    TestAssignmentResultTable,
    TestAssignmentTable,
    TestResultColumn,
    TestResultTable,
    column_group,
)
from dysleksi.utils import reverse_ordering, scan_static_files

# Logger for errors encountered server-side (i.e. by any view)
logger = logging.getLogger(__name__)

# Errors and warnings reported by the browser are logged under their own logger
# name, so they can be told apart from server side errors in the container log.
client_error_logger = logging.getLogger("dysleksi.javascript")


class UserTypeMixin(LoginRequiredMixin):
    def get_template_prefix(self) -> str:
        # Override this in subclass
        return "dysleksi"  # pragma: no cover

    def get_template_names(self) -> list[str]:
        # Find template name matching prefix and user type
        prefix = self.get_template_prefix()
        if isinstance(self.user, User):
            if self.user.is_teacher:
                return [f"{prefix}/teacher.html"]
            if self.user.is_student:
                return [f"{prefix}/student.html"]
            if self.user.is_staff or self.user.is_superuser:
                return [f"{prefix}/staff.html"]
        return [f"{prefix}/other.html"]


class ObjectPermissionsMixin:

    actions_required = ["view"]

    def test_permissions(self, object):
        # Raises exceptions if user does not have access to the object
        if not isinstance(object, ModelPermissionsMixin):
            raise ImproperlyConfigured
        for action in self.actions_required:
            if not object.has_permission(self.user, action):
                raise PermissionDenied(
                    f"{self.user.username} does not have permissions"
                )

    def get_object(self, queryset=None):
        object = super().get_object(queryset)
        self.test_permissions(object)
        return object


class NavigationMixin:
    def add_navigation_context(
        self,
        context_data,
        current_class: Class | None,
        current_assignment: TestAssignment | None,
    ):
        user = self.user  # type: ignore[attr-defined]
        if user.is_teacher:
            # Add context for navigation menu (classes)
            # For a læsevejleder this is every class at their schools
            context_data["teacher_classes"] = user.accessible_classes
            context_data["current_class"] = current_class
            # Add context for navigation menu (results)
            context_data["teacher_results"] = (
                user.accessible_assignments.annotate_status()
                .filter_finished()
                .order_by("klasse__name", "student__last_name")
            )
            context_data["current_assignment"] = current_assignment


class RootView(UserTypeMixin, NavigationMixin, TemplateView):
    def get(self, request, *args, **kwargs):
        if not self.user.is_anonymous and self.user.is_teacher:
            return redirect("dysleksi:class_list")
        if not self.user.is_anonymous and self.user.is_test_leader:
            return redirect("dysleksi:dyslexia_assignment_list")
        return super().get(request, *args, **kwargs)

    def get_template_prefix(self) -> str:
        return "dysleksi/lobby"

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context_data = super().get_context_data(**kwargs)
        if not self.user.is_anonymous and self.user.is_student:
            context_data["student"] = self.user
        return context_data


class AssignmentView(
    UserTypeMixin,
    ObjectPermissionsMixin,
    NavigationMixin,
    DetailViewLogMixin,
    DetailView,
):
    model = TestAssignment
    context_object_name = "test_assignment"

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.user.is_student:
            if self.object.responses.filter(student=self.user, completed=True).exists():
                return redirect("dysleksi:root")
        else:
            # A teacher opening the test-room is what starts the test, and makes
            # it the test that its students are invited into from the lobby
            self.object.start()
        return super().get(request, *args, **kwargs)

    def get_template_names(self) -> list[str]:
        if self.user.is_test_leader:
            return ["dysleksi/admin/test_assignment/detail_dyslexia.html"]
        if self.user.is_superuser or self.user.is_teacher:
            if self.object.test.test_type == TestType.INDIVIDUAL:
                return ["dysleksi/admin/test_assignment/detail_individual.html"]
            else:
                return ["dysleksi/admin/test_assignment/detail_group.html"]

        return super().get_template_names()

    def get_template_prefix(self) -> str:
        if self.user.is_superuser or self.user.is_teacher or self.user.is_student:
            return "dysleksi/screening"
        raise ValueError("User is neither teacher nor student")  # pragma: no cover

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        assignment = self.object
        test = Test.objects.get(pk=assignment.test_id)
        context["test_contents"] = test.to_json(self.object)
        if assignment.klasse:
            if assignment.student_subset.exists():
                students = assignment.student_subset
            else:
                students = assignment.klasse.students
            students = list(students.order_by("first_name", "last_name"))
        else:
            students = [assignment.student]
        # All students taking part in the test, whether or not they have joined
        context["students"] = [
            {
                "id": student.id,
                "firstName": student.first_name,
                "lastName": student.last_name,
            }
            for student in students
        ]
        room_type = self.get_room_type()
        testpart_count = test.parts.count()
        context["student_count"] = len(students) if assignment.klasse else None
        context["testpart_count"] = testpart_count
        context["test_type"] = room_type
        context["test_type_label"] = {
            "group": _("Gruppetest"),
            "individual": _("Individueltest"),
            "dyslexia": _("Dysleksitest"),
        }[room_type]
        context["student"] = self.user
        context["room_type"] = room_type
        if test.custom:
            context["test_name"] = _("Deltest")
        else:
            context["test_name"] = _("Testpakke '{name}'").format(name=test.name)
        context["class_name"] = assignment.klasse_name or ", ".join(
            [c.name for c in assignment.student.classes.all()]
        )
        context["static_files"] = scan_static_files()
        # Where and how `static/js/screening/window-lock.js` should claim the
        # right to run this assignment.
        context["window_lock_config"] = {
            "url": reverse("dysleksi:window_lock", kwargs={"pk": assignment.pk}),
            "csrf_token": get_token(self.request),
        }
        # Where and how the teacher's `controlroom.js` should store its messages
        context["message_sync_config"] = {
            "url": reverse("dysleksi:store_message", kwargs={"pk": assignment.pk}),
            "csrf_token": get_token(self.request),
        }

        self.add_navigation_context(context, assignment.class_for_nav, None)
        context["class"] = assignment.class_for_nav

        if assignment.class_for_nav:
            context["cancel_url"] = reverse("dysleksi:class_list")
        else:
            context["cancel_url"] = reverse("dysleksi:root")

        return context

    def get_room_type(self) -> str:
        if self.object.klasse is not None:
            return "group"
        elif self.object.test.test_type == TestType.DYSLEXIA:
            return "dyslexia"
        else:
            return "individual"


class WindowLockView(
    LoginRequiredMixin, ObjectPermissionsMixin, SingleObjectMixin, View
):

    model = TestAssignment
    http_method_names = ["post"]

    # Amount of seconds to wait before releasing the lock (if not renewed)
    timeout = 16

    def get_object(self, queryset=None):
        # Fast path: check if we already have a cached version of the requested object
        cache = caches["chat"]
        pk = self.kwargs.get(self.pk_url_kwarg)
        key = f"assignment.{pk}"
        cached_obj = cache.get(key)
        if cached_obj is not None:
            return cached_obj
        # Slow path: query database and check permissions. Store object in cache if
        # found.
        obj = super().get_object(queryset=queryset)
        cache.set(key, obj)
        return obj

    def post(self, request, *args, **kwargs) -> HttpResponse:
        payload = json.loads(request.body)
        window_id = payload["windowId"]

        assignment = self.get_object()

        key = self.lock_key(assignment)
        if payload.get("release"):
            self.release(key, window_id)
            return JsonResponse({"granted": False})
        granted = self.claim(key, window_id, bool(payload.get("acquire")))
        return JsonResponse({"granted": granted})

    def claim(self, key: str, window_id: str, acquire: bool) -> bool:
        cache = caches["chat"]

        if acquire and self.user.is_student:
            # When a student starts a test, grant the lock.
            cache.set(key, window_id, timeout=self.timeout)
            return True

        if cache.add(key, window_id, timeout=self.timeout):
            # If the key is not yet in the cache; Grant the lock
            return True

        if cache.get(key) == window_id:
            # If the key is already in the cache; Renew the lock
            cache.touch(key, self.timeout)
            return True
        return False

    def release(self, key: str, window_id: str) -> None:
        cache = caches["chat"]
        if cache.get(key) == window_id:
            cache.delete(key)

    def lock_key(self, assignment: TestAssignment) -> str:
        # For students the lock is uniqe for each user-id/assignment-id combination
        if self.user.is_student:
            return f"window_lock:student:{assignment.pk}:{self.user.pk}"

        # For teachers the lock is unique for each assignment-id. Because a class
        # can have multiple teachers. When teacher1 starts a test, teacher2 should not
        # be able to also come in and try and control the test.
        return f"window_lock:teacher:{assignment.pk}"


class MessageStorageView(
    LoginRequiredMixin, ObjectPermissionsMixin, SingleObjectMixin, View
):
    model = TestAssignment
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs) -> HttpResponse:
        # Refuses the request if this user has no business in the assignment
        self.get_object()

        for content in json.loads(request.body):
            if content["event"] in HandledEvent:
                self.store_message(content)
        return HttpResponse(status=204)

    def store_message(self, content: dict) -> None:
        # Messages about a student contain a "student" key.
        # Messages about the test itself do not
        student = content.get("student")
        message, created = Message.objects.get_or_create(
            uuid=content["uuid"],
            defaults={
                "event": content["event"],
                "data": content,
                "user_id": student["id"] if student is not None else self.user.pk,
            },
        )
        if created:
            # Only handle messages that were not already stored
            message.handle()


class ClassListView(GroupRequiredMixin, NavigationMixin, SingleTableView):
    model = Class
    table_class = ClassTable
    groups_required = [TEACHERS]
    template_name = "dysleksi/admin/class/list.html"

    def get_queryset(self):
        qs = super().get_queryset().filter_user_permissions(self.user, "view")
        if not self.user.is_reading_supervisor:
            qs = qs.filter(is_main=True)
        qs = qs.annotate_test_status()
        return qs

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, None, None)
        return context_data


class ClassDetailView(
    GroupRequiredMixin,
    ObjectPermissionsMixin,
    SingleTableMixin,
    NavigationMixin,
    DetailViewLogMixin,
    DetailView,
):
    model = Class
    table_class = ClassStudentTable
    groups_required = [TEACHERS]
    template_name = "dysleksi/admin/class/detail.html"

    def get_logged_items(self):
        # The page lists the students of the class, so log access to them too
        return [self.object, *self.object.students.all()]

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, self.object, None)

        # TODO: if Tabulex data indicates who is "kontaktlærer", display that teacher
        context_data["teacher"] = self.object.teachers.first()

        context_data["active_tab"] = self.request.GET.get("tab", "master-data-tab")

        assignments = self.object.testassignment_set.annotate_status()
        context_data["completed_test_assignments"] = assignments.filter_finished()
        context_data["planned_test_assignments"] = assignments.filter(
            status__in=(TestAssignmentStatus.PLANNED, TestAssignmentStatus.IN_PROGRESS)
        )

        return context_data

    def get_table_data(self):
        # Return all students in this class (for `ClassStudentTable`)
        return self.object.students.all()


class StudentDetailView(
    GroupRequiredMixin,
    ObjectPermissionsMixin,
    NavigationMixin,
    DetailViewLogMixin,
    DetailView,
):
    model = Student
    groups_required = [TEACHERS]
    template_name = "dysleksi/admin/student/detail.html"

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)

        main_classes = self.object.classes.filter(is_main=True)
        if main_classes.exists():
            main_class = main_classes.first()
            context_data["main_class"] = main_class
            # TODO: find the "klasselærer" among all teachers of this class?
            context_data["teacher"] = main_class.teachers.first()
        else:
            main_class = None

        self.add_navigation_context(context_data, main_class, None)

        assignments = TestAssignment.objects.filter(
            Q(student=self.object) | Q(klasse__students=self.object)
        ).annotate_status()
        context_data["completed_test_assignments"] = assignments.filter_finished()

        skills = self.get_skills()
        context_data["skills"] = skills
        context_data["has_development"] = any(skill["development"] for skill in skills)
        context_data["categories"] = CorrectnessCategory.non_default().order_by(
            "upper_proportion_limit"
        )
        context_data["CorrectnessCategories"] = CorrectnessCategory.pk_map()

        return context_data

    def get_part_responses(self) -> PartResponseQuerySet:
        return (
            PartResponse.objects.filter(
                testresponse__student=self.object,
                testresponse__completed=True,
                testresponse__cancelled=False,
                completed=True,
            )
            .annotate_score("score", Q(question__is_practice=False))
            .annotate_questions_count("questions_count", Q(is_practice=False))
            .annotate_proportion("questions_count", "score", "proportion")
            .annotate_percentage("proportion", "percentage")
            .annotate_score_category("proportion", "category")
            .select_related("testpart", "testresponse__assignment__test")
            .order_by("started_at", "pk")
        )

    def get_skills(self) -> List[Dict[str, Any]]:
        by_part: Dict[int, List[PartResponse]] = {}
        for part_response in self.get_part_responses():
            by_part.setdefault(part_response.testpart_id, []).append(part_response)

        skills = []
        for part_pk, responses in sorted(by_part.items()):
            latest = responses[-1]
            skills.append(
                {
                    "part": latest.testpart,
                    "test": latest.testresponse.assignment.test,
                    "response": latest,
                    "subgroups": CorrectnessCategory.partition_question_count(
                        latest.questions_count  # type: ignore[attr-defined]
                    ),
                    # There is nothing to develop from until the second test
                    "development": (
                        self.get_development(responses) if len(responses) > 1 else None
                    ),
                }
            )

        return skills

    @staticmethod
    def get_development(responses: List[PartResponse]) -> Dict[str, Any]:
        columns = []
        for response in responses:
            subgroups = CorrectnessCategory.partition_question_count(
                response.questions_count  # type: ignore[attr-defined]
            )
            columns.append(
                {
                    "response": response,
                    "ranges": {
                        subgroup.category.pk: subgroup for subgroup in subgroups
                    },
                }
            )

        return {
            "columns": columns,
            "plot": [
                response.percentage  # type: ignore[attr-defined]
                for response in responses
            ],
        }


class TestAssignmentListView(
    GroupRequiredMixin, NavigationMixin, ListViewLogMixin, SingleTableView
):
    model = TestAssignment
    table_class = TestAssignmentTable
    groups_required = [TEACHERS]
    template_name = "dysleksi/admin/test_assignment/list.html"

    def get_queryset(self):
        qs = super().get_queryset()

        # Only show test assignments belonging to the teacher viewing the page
        qs = qs.filter_user_permissions(self.user, "view")

        # Filter on class, if given
        if self.current_class is not None:
            qs = qs.filter(
                Q(klasse__pk=self.current_class.pk)
                | Q(student__classes__pk=self.current_class.pk)
            )

        # Add annotations used by `TestAssignmentTable`
        qs = qs.annotate_school_year()
        qs = qs.annotate_class_name()
        qs = qs.annotate_status()
        qs = qs.order_by("-start_date_time", "-id")
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        self.add_navigation_context(context, self.current_class, None)
        context["class"] = self.current_class
        return context

    @cached_property
    def current_class(self) -> Class | None:
        class_pk = self.kwargs.get("class_pk")
        if class_pk is not None:
            return Class.objects.get(pk=class_pk)
        return None


class DyslexiaTestAssignmentListView(
    GroupRequiredMixin, NavigationMixin, ListViewLogMixin, SingleTableView
):
    model = TestAssignment
    table_class = DyslexiaTestAssignmentTable
    groups_required = [TEST_LEADERS]
    template_name = "dysleksi/admin/test_assignment/list_dyslexia.html"

    def get_queryset(self):
        qs = super().get_queryset()
        # Only show dyslexia tests
        qs = qs.filter(test__test_type=TestType.DYSLEXIA)
        # Only show test assignments belonging to the test leader viewing the page
        qs = qs.filter_user_permissions(self.user, "view")
        # Add annotations used by `TestAssignmentTable`
        qs = qs.annotate_status()
        qs = qs.order_by("-start_date_time", "-id")
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        self.add_navigation_context(context, None, None)
        return context


class StartAssignmentView(GroupRequiredMixin, NavigationMixin, CreateView):
    template_name = "dysleksi/lobby/start_room.html"
    model = TestAssignment
    form_class = StartRoomForm
    groups_required = [TEACHERS]

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, None, None)
        return context_data

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["teacher"] = self.request.user.subclass_instance()
        return kwargs

    def get_success_url(self):
        if self.object.planned_date_time is not None or self.on_behalf_of_teacher:
            return reverse(
                "dysleksi:class_assignment_list",
                kwargs={"class_pk": self.object.class_for_nav.pk},
            )
        else:
            return reverse("dysleksi:room", kwargs={"pk": self.object.pk})

    def form_valid(self, form):
        self.on_behalf_of_teacher = form.cleaned_data.get("on_behalf_of_teacher") == "y"
        student_subset = self._get_student_subset(form)
        with transaction.atomic():
            if student_subset:
                self.object = self.create_assignment_for_student_subset(
                    form, student_subset
                )
            elif form.cleaned_data["test_parts"]:
                test = self.create_test_from_test_parts(form)
                # Create test assignment using `test`
                self.object = form.save(commit=False)
                self.object.test = test
                self.object.save()
            else:
                # Implicitly sets `self.object` to the created `TestAssignment`
                super().form_valid(form)

            # Note: our `get_success_url` depends on `self.object` being set
            return HttpResponseRedirect(self.get_success_url())

    def create_assignment_for_student_subset(
        self, form, student_subset: QuerySet[Student]
    ) -> TestAssignment:
        if form.cleaned_data["test_parts"]:
            test = self.create_test_from_test_parts(form)
        else:
            test = form.cleaned_data["test"]
        assignment = TestAssignment.objects.create(
            test=test,
            teacher=form.teacher,
            klasse=form.cleaned_data["klasse"],
            planned_date_time=form.get_planned_date_time(),
            name=form.cleaned_data["name"],
        )
        assignment.student_subset.set(student_subset)
        return assignment

    def create_test_from_test_parts(self, form) -> Test:
        # Create test
        test = Test.objects.create(
            name=self._get_test_name(form),
            test_type=form.cleaned_data["test_type"],
            custom=True,
        )
        # Add the selected test parts
        for test_part in form.cleaned_data["test_parts"]:
            test.parts.add(test_part)
        return test

    def _get_test_name(self, form) -> str:
        test_parts = form.cleaned_data["test_parts"]
        if len(test_parts) > 1:
            return _("{num} deltests").format(num=len(test_parts))
        elif len(test_parts) == 1:
            return "{test_part_name}".format(test_part_name=test_parts[0].name)
        else:
            raise ValueError(  # pragma: no cover
                "cannot create test name for %d test parts", len(test_parts)
            )

    def _get_student_subset(self, form) -> QuerySet[Student]:
        students = form.cleaned_data["students"]
        klasse = form.cleaned_data["klasse"]
        if klasse is None or students.count() == klasse.students.count():
            return Student.objects.none()
        return students


class StartDyslexiaTestView(GroupRequiredMixin, NavigationMixin, CreateView):
    template_name = "dysleksi/lobby/start_dyslexia_test.html"
    model = TestAssignment
    form_class = StartDyslexiaTestForm
    groups_required = [TEST_LEADERS]

    def post(self, request, *args, **kwargs):
        if self.user_is_permitted_via_group(request.user):
            return super().post(request, *args, **kwargs)
        else:
            raise PermissionDenied()

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, None, None)
        return context_data

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["test_leader"] = self.request.user.subclass_instance()
        return kwargs

    def get_success_url(self):
        return reverse("dysleksi:assignment_detail", kwargs={"pk": self.object.pk})

    def form_valid(self, form):
        with transaction.atomic():
            # Implicitly sets `self.object` to the created `TestAssignment`
            super().form_valid(form)
            # Note: our `get_success_url` depends on `self.object` being set
            return HttpResponseRedirect(self.get_success_url())


class AssignmentDetailView(GroupRequiredMixin, NavigationMixin, DetailView):
    template_name = "dysleksi/admin/test_assignment/detail.html"
    model = TestAssignment
    context_object_name = "assignment"
    groups_required = [TEST_LEADERS]

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)

        context_data["cpr_person"] = cpr_person = CPRPerson(
            cpr=f"{self.object.student.cpr:010d}",
            first_name=self.object.student.first_name,
            last_name=self.object.student.last_name,
            parents=[],
        )

        completed = self.object.responses.filter(
            student=self.object.student, completed=True
        )
        context_data["completed"] = completed.exists()
        if completed.exists():
            context_data["completed_at"] = (
                completed.latest("pk").history.latest("history_date").history_date
            )

        # If consent is required, add the URL that parent or guardian need to visit
        # to the page shown to the test leader (for testing purposes.)
        consent_request = getattr(self.object, "consentrequest", None)
        if cpr_person.consent_required and consent_request is not None:
            context_data["consent_url"] = self.request.build_absolute_uri(
                reverse("dysleksi:consent_start", kwargs={"pk": consent_request.pk})
            )

        self.add_navigation_context(context_data, None, self.object)
        return context_data


class PaginationMixin:

    def get_page_size(self) -> int:
        raise NotImplementedError  # pragma: no cover

    def get_items(self) -> QuerySet:
        raise NotImplementedError  # pragma: no cover

    def get_pagination_buttons_count(self):
        return 0

    def get_pagination(self):
        count = self.get_items().count()
        page = self.get_current_page()
        page_size = self.get_page_size()
        return {
            "current_page": page,
            "current_first": min(((page - 1) * page_size) + 1, count),
            "current_last": min(page * page_size, count),
            "total_count": count,
            "page_size": page_size,
            "last_page": ceil(count / page_size),
            "button_range": self.get_pagination_buttons_range(),
        }

    def get_current_page(self) -> int:
        page_str = self.request.GET.get("page")  # type: ignore[attr-defined]
        return int(page_str) if page_str is not None else 1

    def get_current_items(self) -> QuerySet[TestPart]:
        page = self.get_current_page()
        pagesize = self.get_page_size()
        start = (page - 1) * pagesize
        end = page * pagesize
        return self.get_items()[start:end]

    def get_pagination_buttons_range(self):
        return self.pagination_buttons_range(
            self.get_current_page(),
            ceil(self.get_items().count() / self.get_page_size()),
            self.get_pagination_buttons_count(),
        )

    @staticmethod
    def pagination_buttons_range(current_page, pages_count_total, buttons_count):
        if buttons_count > 0:
            first = max(current_page - int(ceil(buttons_count - 1) / 2), 1)
            last = first + buttons_count - 1
            if last > pages_count_total:
                first -= last - pages_count_total
                last = pages_count_total
            if first < 1:
                first = 1
            return list(range(first, last + 1))
        return []

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        context_data["pagination"] = self.get_pagination()
        return context_data


class TableExportMixin:

    def get_export_title(self) -> str:
        raise NotImplementedError  # pragma: no cover

    def render_to_response(self, context, **response_kwargs):
        export_format = self.request.GET.get("export")  # type: ignore[attr-defined]
        if export_format is None:
            return super().render_to_response(  # type: ignore[misc]
                context, **response_kwargs
            )
        title = self.get_export_title()
        filename = f"{slugify(title)}.{export_format}"
        headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
        table = context["table"]
        columns = [
            column.column
            for column in table.columns.iterall()
            if not column.column.exclude_from_export
        ]
        if export_format == "pdf":
            header, *rows = table.as_values()
            rows = [
                [
                    (
                        column.render(value)
                        if isinstance(column, PercentageColumn)
                        else value
                    )
                    for column, value in zip(columns, row)
                ]
                for row in rows
            ]
            html = render_to_string(
                "dysleksi/admin/export.html",
                {"title": title, "headers": header, "rows": rows},
            )
            return HttpResponse(
                HTML(string=html).write_pdf(),
                content_type="application/pdf",
                headers=headers,
            )
        if export_format == "csv":
            response = HttpResponse(
                content_type="text/csv; charset=utf-8", headers=headers
            )
            writer = csv.writer(response, delimiter=";")
            for row in table.as_values():
                writer.writerow(
                    str(value).replace(".", ",") if isinstance(value, float) else value
                    for value in row
                )
            return response
        workbook = Workbook()
        sheet = workbook.active
        for row in table.as_values():
            sheet.append(row)
        for column, cells in zip(columns, sheet.iter_cols(min_row=2)):
            if isinstance(column, PercentageColumn):
                for cell in cells:
                    cell.number_format = "0%"
        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers=headers,
        )
        workbook.save(response)
        return response


class StatsView(
    GroupRequiredMixin,
    NavigationMixin,
    TableExportMixin,
    SingleTableMixin,
    TemplateView,
):
    groups_required = [READING_SUPERVISORS]
    table_class = StatsTable
    table_pagination = False
    template_name = "dysleksi/admin/stats/stats.html"

    @cached_property
    def institutions(self) -> QuerySet[Institution]:
        if self.user.is_superuser:
            return Institution.objects.all()
        return self.user.institutions.all()

    @cached_property
    def form(self) -> StatsFilterForm:
        return StatsFilterForm(self.institutions, self.request.GET or None)

    @staticmethod
    def risk_group(proportion: float) -> str:
        percentage = 100 * proportion
        if percentage < settings.RISK_GROUP_AT_RISK_BELOW:  # type: ignore[misc]
            return "at_risk"
        if percentage < settings.RISK_GROUP_POTENTIAL_BELOW:  # type: ignore[misc]
            return "potential"
        return "ok"

    def get_rows(self) -> List[Dict[str, Any]]:
        filters = self.form.filters
        packages = {
            test_package_name(grade, period): grade
            for grade in GRADES
            for period in TEST_PERIODS
        }
        tests = {
            test.pk: test
            for test in Test.objects.filter(
                name__in=packages,
                custom=False,
                test_type__in=[TestType.GROUP, TestType.INDIVIDUAL],
            ).annotate(
                questions_count=Count(
                    "parts__questions", filter=Q(parts__questions__is_practice=False)
                )
            )
        }
        students = (
            Student.objects.filter(
                classes__is_main=True,
                classes__school_year_start=filters["school_year"],
                classes__level__in=GRADES,
                classes__institution__in=(
                    [filters["school"]] if filters["school"] else self.institutions
                ),
            )
            .annotate(level=Cast("classes__level", IntegerField()))
            .only("cpr")
        )
        # A student who took a test more than once is judged by the latest response
        latest_responses = (
            TestResponse.objects.filter(
                student__in=students.values("pk"),
                assignment__test__in=tests,
                completed=True,
                cancelled=False,
            )
            .order_by("student", "assignment__test", "-pk")
            .distinct("student", "assignment__test")
        )
        responses = (
            TestResponse.objects.filter(pk__in=latest_responses.values("pk"))
            .annotate_correct_count("correct_count")
            .values_list("student_id", "assignment__test_id", "correct_count")
        )

        counts: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
        students_by_pk = {student.pk: student for student in students}
        for student in students_by_pk.values():
            for package, grade in packages.items():
                if grade == student.level:
                    counts[package, student.gender]["students"] += 1
        for student_pk, test_pk, correct_count in responses:
            student = students_by_pk[student_pk]
            test = tests[test_pk]
            if packages[test.name] == student.level:
                risk = self.risk_group(correct_count / test.questions_count)
                counts[test.name, student.gender][f"tested_{test.test_type}"] += 1
                counts[test.name, student.gender][f"{risk}_{test.test_type}"] += 1

        rows = []
        for package, grade in packages.items():
            by_gender = {gender: counts[package, gender] for gender in Gender}
            total = sum(by_gender.values(), Counter())
            for gender, count in [*by_gender.items(), ("total", total)]:
                if gender == Gender.UNKNOWN and not count:
                    continue
                row = {
                    "grade": grade,
                    "test_package": package,
                    "gender": gender,
                    "students": count["students"],
                }
                for test_type in (TestType.GROUP, TestType.INDIVIDUAL):
                    for key in ("tested", "at_risk", "potential", "ok"):
                        row[f"{key}_{test_type}"] = count[f"{key}_{test_type}"]
                    row[f"untested_{test_type}"] = (
                        count["students"] - count[f"tested_{test_type}"]
                    )
                rows.append(row)
        return rows

    def is_shown(self, row: Dict[str, Any]) -> bool:
        filters = self.form.filters
        return row["grade"] in filters["grades"] and (
            row["gender"] != "total"
            if filters["gender"] == "split"
            else row["gender"] == filters["gender"]
        )

    def get_table_data(self):
        rows = self.get_rows()
        if "export" in self.request.GET:
            # Export the rows and columns which are shown on the screen
            rows = [row for row in rows if self.is_shown(row)]
        return rows

    def get_table_kwargs(self):
        filters = self.form.filters
        test_types = {TestType.GROUP, TestType.INDIVIDUAL}
        if filters["test_type"] != "both":
            test_types = {filters["test_type"]}
        hidden_columns = [
            name
            for name in StatsTable.base_columns
            if name.endswith(("_group", "_individual"))
            and (
                name.rsplit("_", 1)[1] not in test_types
                or (name.startswith("untested_") and not filters["untested"])
            )
        ]
        return {
            "exclude": hidden_columns if "export" in self.request.GET else (),
            "attrs": {
                "class": "table stats-table",
                "data-grades": " ".join(map(str, filters["grades"])),
                "data-gender": filters["gender"],
                "data-test-type": filters["test_type"],
                "data-untested": "true" if filters["untested"] else "false",
            },
        }

    def get_export_title(self) -> str:
        school_years = dict(
            self.form.fields["school_year"].choices  # type: ignore[attr-defined]
        )
        return _("Elever i risikogrupper, skoleåret %(school_year)s") % {
            "school_year": school_years.get(self.form.filters["school_year"], "")
        }

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, None, None)
        context_data["form"] = self.form
        context_data["filters"] = self.form.filters
        context_data["title"] = self.get_export_title()
        return context_data


class AssignmentResultListView(TestAssignmentListView):
    template_name = "dysleksi/admin/test_assignment/result_list.html"
    groups_required = [TEACHERS, TEST_LEADERS]

    def get_table_class(self):
        if self.user.is_test_leader:
            return DyslexiaTestAssignmentResultTable
        return TestAssignmentResultTable

    def get_queryset(self):
        qs = super().get_queryset().select_related("student", "test")
        if self.user.is_test_leader:
            # A test leader may open an unfinished dyslexia test again
            return qs.annotate_result_status()
        return qs.filter_finished()

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        self.add_navigation_context(context_data, None, None)
        return context_data


class AssignmentResultsView(
    GroupRequiredMixin,
    PaginationMixin,
    ObjectPermissionsMixin,
    NavigationMixin,
    DetailViewLogMixin,
    TableExportMixin,
    DetailView,
):
    # Results view of as Class' responses to an entire Test
    groups_required = [TEACHERS, TEST_LEADERS]
    model = TestAssignment
    table_class = TestResultTable
    template_name = "dysleksi/admin/test_responses/group/list.html"

    def get_logged_items(self):
        # The page shows the results of every student in the class
        return [self.object, *self.object.responses.all()]

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.test.test_type != TestType.GROUP:
            return redirect(
                "dysleksi:test_assignment_student_results",
                assignment_pk=self.kwargs["pk"],
                response_pk=self.object.responses.values_list("pk", flat=True)[0],
            )

        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_by_category(self):
        key = "all_correct"
        count_key = f"{key}_count"
        proportion_key = f"{key}_proportion"
        category_key = f"{key}_category"

        questions_count: int = TestQuestion.objects.filter(
            part__tests=self.object.test, is_practice=False
        ).count()

        # Data til kasserne i toppen, hvor hver kategori har nogle elever
        # Hver entry i qs er en elevs besvarelse af hele testen
        qs: TestResponseQuerySet = (
            self.object.responses.all()
            # Annotér med antallet af korrekte svar i hele testen
            .annotate_correct_count(count_key)
            # Annotér med andelen af korrekte svar i hele testen (float mellem 0 og 1)
            .annotate_proportion(count_key, proportion_key, questions_count)
            # Annotér kategorien af korrekte svar i hele testen (pk på ResultCategory)
            .annotate_score_category(proportion_key, category_key)
        )
        return [
            {
                "color": category.color_key,
                "label": category.label,
                "items": qs.filter(**{category_key: category.pk}).order_by(count_key),
            }
            for category in CorrectnessCategory.objects.all().order_by(
                "is_default", "upper_proportion_limit"
            )
        ]

    def get_table(self):
        # Data til tabellen, hvor linjerne er elever og kolonnerne er deltests
        qs: TestResponseQuerySet = (
            self.object.responses.all()
            # Annotér med antallet af korrekte svar i hele testen
            .annotate_correct_count("total_score")
            # Annotér med rangering ud fra rækkefølge
            .annotate_ordering("total_score", "rank", False)
        )
        exporting = "export" in self.request.GET
        parts = self.get_items() if exporting else self.get_current_items()
        extra_columns = []
        for part in parts:
            key = f"part_{part.pk}_correct"
            count_key = f"{key}_count"
            proportion_key = f"{key}_proportion"
            category_key = f"{key}_category"
            part_questions_count = part.questions.filter(is_practice=False).count()
            # Antallet af besvarede spørgsmål i denne deltest for hele klassen
            part_answers_count = QuestionResponse.objects.filter(
                partresponse__testresponse__assignment=self.object,
                partresponse__testpart=part,
                question__is_practice=False,
            ).count()
            qs = (
                # Annotér med antallet af korrekte svar i denne Part
                qs.annotate_correct_count(count_key, Q(partresponses__testpart=part))
                # Annotér med andelen af korrekte svar i denne Part
                # (float mellem 0 og 1)
                .annotate_proportion(count_key, proportion_key, part_questions_count)
                # Annotér kategorien af korrekte svar i denne Part
                # (red, yellow, green, blue)
                .annotate_score_category(proportion_key, category_key)
            )
            # Tilføj en søjle til data for denne Part
            extra_columns.append(
                (
                    key,
                    TestResultColumn(
                        template_name="dysleksi/admin/test_responses/group/score.html",
                        footer_template_name="dysleksi/admin/"
                        "test_responses/group/footer.html",
                        verbose_name=(
                            _("%(part_name)s (antal korrekte svar)")
                            % {"part_name": part.localized_name}
                            if exporting
                            else part.localized_name
                        ),
                        accessor=count_key,
                        extra_context={  # til brug i template for celle
                            "count_key": count_key,
                            "proportion_key": proportion_key,
                            "category_key": category_key,
                            "CorrectnessCategories": {
                                category.pk: category
                                for category in CorrectnessCategory.objects.all()
                            },
                            "object": self.object,
                            "part": part,
                        },
                        average_value_modifier=partial(
                            lambda average_count, part_questions_count: {
                                # Til brug i template for footer,
                                # som viser opsummeringen
                                # average_count er det gennemsnitlige antal korrekte
                                # besvarelser af denne deltest for hele klassen
                                # "count": average_count,
                                # "total": part_questions_count,
                                # "proportion": average_count / part_questions_count,
                                "category": CorrectnessCategory.categorize_proportion(
                                    (average_count or 0) / part_questions_count
                                ),
                            },
                            part_questions_count=part_questions_count,
                        ),
                        subgroups=CorrectnessCategory.partition_question_count(
                            part_questions_count
                        ),
                        assignment=self.object,
                        part=part,
                        total_answers=part_answers_count,
                        orderable=False,
                    ),
                )
            )
        e = 0
        while not exporting and len(extra_columns) % self.get_page_size() != 0:
            extra_columns.append((f"empty_{e}", EmptyColumn()))
            e += 1
        qs = qs.order_by(*self.get_ordering())
        return self.table_class(data=qs, extra_columns=extra_columns)

    def get_page_size(self) -> int:
        return settings.RESULT_TABLE_SIZE  # type: ignore[misc]

    def get_items(self) -> QuerySet[TestPart]:
        return self.object.test.parts.all()

    def get_export_title(self) -> str:
        return _("Klasse %(class_name)s - %(test_name)s") % {
            "class_name": self.object.klasse_name,
            "test_name": self.object.test.name,
        }

    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get("only_table") == "true":
            return HttpResponse(context["table"].as_html(self.request))
        else:
            return super().render_to_response(context, **response_kwargs)

    def get_ordering(self):
        sort = self.request.GET.get("sort", "student")
        desc = False
        if sort.startswith("-"):
            desc = True
            sort = sort[1:]
        if sort == "student":
            ordering = [
                "student__first_name",
                "student__last_name",
            ]
        else:
            ordering = [f"{sort}_count"]
        return reverse_ordering(ordering) if desc else ordering

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        if self.request.GET.get("only_table") != "true":
            context_data.update(
                {
                    "by_category": self.get_by_category(),
                }
            )
        context_data.update(
            {
                "request": self.request,
                "table": self.get_table(),
                "CorrectnessCategories": {
                    category.pk: category
                    for category in CorrectnessCategory.objects.all()
                },
                "sort": self.request.GET.get("sort", "rank"),
            }
        )
        self.add_navigation_context(context_data, None, self.object)
        context_data["assignment"] = self.object
        return context_data


class AssignmentResultsFlagView(GroupRequiredMixin, ObjectPermissionsMixin, UpdateView):
    model = TestResponse
    fields = ("flagged",)
    groups_required = [TEACHERS]
    actions_required = ["view", "change"]

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return JsonResponse({"flagged": self.object.flagged})

    def form_valid(self, form):
        self.object = form.save()
        return JsonResponse({"flagged": self.object.flagged})


class AssignmentPartResultsView(
    GroupRequiredMixin,
    ObjectPermissionsMixin,
    NavigationMixin,
    ListViewLogMixin,
    TableExportMixin,
    ListView,
):
    # Results view of as Class' responses to a single TestPart
    groups_required = [TEACHERS]
    model = PartResponse
    table_class = PartResultTable
    template_name = "dysleksi/admin/part_responses/group/list.html"

    def get(self, request, *args, **kwargs):
        self.assignment = get_object_or_404(
            TestAssignment, pk=self.kwargs["assignment_pk"]
        )
        self.test_permissions(self.assignment)
        self.part = get_object_or_404(TestPart, pk=self.kwargs["testpart_pk"])
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        return (
            PartResponse.objects.filter(
                testresponse__assignment=self.assignment,
                testpart=self.part,
            )
            .annotate_questionresponses_count(
                "responses_count",
                Q(question__is_practice=False),
            )
            .annotate_questionresponses_count(
                "correct_count",
                Q(correctness=Correctness.CORRECT, question__is_practice=False),
            )
            .annotate_questionresponses_count(
                "almost_correct_count",
                Q(correctness=Correctness.PARTIAL, question__is_practice=False),
            )
            # Procenten regnes af scoren, hvor et næsten rigtigt svar tæller en halv
            .annotate_score(
                "score",
                Q(question__is_practice=False),
            )
            .annotate_proportion("responses_count", "score", "correct_proportion")
            .annotate_percentage("correct_proportion", "correct_percentage")
            .annotate_ordering("score", "rank", False)
            .annotate_question_sum_answer_time(
                "total_answer_time", Q(question__is_practice=False)
            )
            .annotate_question_average_answers_per_minute(
                "responses_count", "total_answer_time", "answers_per_minute"
            )
        ).order_by(*self.get_ordering())

    def get_ordering(self) -> List[str]:
        sort = self.request.GET.get("sort", "student")
        desc = False
        if sort.startswith("-"):
            desc = True
            sort = sort[1:]
        if sort == "student":
            ordering = [
                "testresponse__student__first_name",
                "testresponse__student__last_name",
            ]
        else:
            ordering = [sort]
        return reverse_ordering(ordering) if desc else ordering

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Figure out which is bigger: The normal upper limit of the categories,
        # or the largest data point
        # Category axis and chart will be scaled by this value, the axis so that
        # the upper category stretches to include this value, shrinking the others.
        # A value that falls into one category will still remain in that category,
        # but move down in the graph as the category shrinks.
        readingspeedcategory_max = (
            ReadingSpeedCategory.objects.order_by("-upper_proportion_limit")
            .values_list("upper_proportion_limit", flat=True)
            .first()
        )
        result_max = max(self.object_list.values_list("answers_per_minute", flat=True))
        y_scale = max(readingspeedcategory_max, result_max)

        context.update(
            {
                "assignment": self.assignment,
                "part": self.part,
                "table": self.get_table(),
                "CorrectnessCategories": CorrectnessCategory.pk_map(),
                "sort": self.request.GET.get("sort", "student"),
                "ReadingSpeedCategories": ReadingSpeedCategory.pk_map(
                    reverse=True, scale_max=y_scale
                ),
                "y_scale": y_scale,
            }
        )
        if self.part.show_normscore_speed_plot:  # pragma: no cover
            context["plot"] = self.get_plot_data()

        self.add_navigation_context(context, None, self.assignment)
        context["assignment"] = self.assignment

        return context

    def get_table(self) -> PartResultTable:
        exclude = (
            () if self.part.has_partially_correct_answers else ("almost_correct_count",)
        )
        return PartResultTable(data=self.object_list, exclude=exclude)

    def get_export_title(self) -> str:
        return _("Klasse %(class_name)s - %(test_name)s - %(part_name)s") % {
            "class_name": self.assignment.klasse_name,
            "test_name": self.assignment.test.name,
            "part_name": self.part.localized_name,
        }

    def get_plot_data(self) -> List[Tuple[float, float]]:  # pragma: no cover
        # x-værdier: normscore (correct_proportion)
        # y-værdier: svar pr. minut
        return [(x.correct_proportion, x.answers_per_minute) for x in self.object_list]


REVERSE_SORTED_QUESTION_GROUPS = {
    "Bogstavbenævnelse",
}


class TestResponseView(
    GroupRequiredMixin,
    PaginationMixin,
    ObjectPermissionsMixin,
    NavigationMixin,
    DetailViewLogMixin,
    TableExportMixin,
    DetailView,
):
    # Results view of a Student's responses to an entire Test
    model = TestResponse
    template_name = "dysleksi/admin/test_response/detail.html"
    chart_template_name = "dysleksi/admin/test_response/chart.html"
    groups_required = [TEACHERS, TEST_LEADERS]

    @cached_property
    def test_type(self) -> TestType:
        return self.object.assignment.test.test_type

    def get_object(self, queryset=...):
        object = get_object_or_404(
            TestResponse,
            assignment=self.kwargs["assignment_pk"],
            pk=self.kwargs["response_pk"],
        )
        self.test_permissions(object)
        return object

    def get_page_size(self) -> int:
        return settings.RESULT_TABLE_SIZE  # type: ignore[misc]

    def get_items(self) -> QuerySet[TestPart]:
        return self.object.assignment.test.parts.filter(
            Exists(TestQuestion.objects.filter(part=OuterRef("pk"), is_practice=False))
        )

    @cached_property
    def group_map(self) -> Dict[int, Dict[str | None, Dict[str | None, str | None]]]:
        # {part.pk: {group_name: {"group_label": ..., "group_key": ... etc.}}}
        part_map: Dict[int, Dict[str | None, Dict[str | None, str | None]]] = {}
        for part in self.get_current_items():
            part_groups: Dict[str | None, Dict[str | None, str | None]] = {}
            for name in part.questions.result_groups_names():
                key = str(name or "").strip().lower().replace(" ", "_")
                key_suffix = "" if name is None else f"_{key}"
                part_groups[name] = {
                    "group_label": name,
                    "group_key": key,
                    "part_pk_key": f"part_{part.pk}{key_suffix}",
                    "key_suffix": key_suffix,
                }
            part_map[part.pk] = part_groups
        return part_map

    @cached_property
    def data(self) -> PartResponseQuerySet:

        # We will annotate part responses such that the value in a given field
        # (e.g. `questions_count`) will be listed under the field name for
        # the whole partresponse, and with a suffix for groupings.
        # For example, the annotation `questions_count` will hold the number
        # of questions for the part, and `questions_count_large` holds the
        # number of questions with the grouping "large"

        # Get a set of all unique (group_name, key_suffix) pairs in self.group_map
        full_group_map = set()
        for group_dict_list in self.group_map.values():
            for group_dict in group_dict_list.values():
                full_group_map.add(
                    (group_dict["group_label"], group_dict["key_suffix"])
                )

        qs = self.object.partresponses.filter(testpart__in=self.get_current_items())

        for group_name, suffix in full_group_map:
            # For one iteration, group_name will be None and suffix will be "",
            # signifying extraction of data for the whole testpart
            # Other iterations hold group_name and group_dict here, and will
            # apply filters to the TestQuestions and QuestionResponses to be counted
            if group_name is not None:
                # Processing a group of questions
                question_q = Q(result_group=group_name)
                response_q = Q(question__result_group=group_name)
                # suffix is e.g. "_store_bogstaver"
            else:
                # Processing whole testpart
                question_q = response_q = Q()
                # suffix is ""

            qs = (
                qs.annotate_questions_count(
                    f"questions_count{suffix}", Q(is_practice=False) & question_q
                )
                .annotate_questions_count(
                    f"questions_with_partially_correct_options{suffix}",
                    Q(questionresponse__correctness=Correctness.PARTIAL)
                    & Q(is_practice=False)
                    & question_q,
                )
                .annotate_questionresponses_count(
                    f"responses_count{suffix}",
                    Q(question__is_practice=False) & response_q,
                )
                .annotate_questionresponses_count(
                    f"correct_count{suffix}",
                    Q(question__is_practice=False, correctness=Correctness.CORRECT)
                    & response_q,
                )
                .annotate_questionresponses_count(
                    f"almost_correct_count{suffix}",
                    Q(question__is_practice=False, correctness=Correctness.PARTIAL)
                    & response_q,
                )
                .annotate_score(
                    f"score{suffix}",
                    Q(question__is_practice=False) & response_q,
                )
                .annotate_proportion(
                    f"responses_count{suffix}",
                    f"score{suffix}",
                    f"correct_proportion_of_answered{suffix}",
                )
                .annotate_percentage(
                    f"correct_proportion_of_answered{suffix}",
                    f"correct_pct_of_answered{suffix}",
                )
                .annotate_proportion(
                    f"questions_count{suffix}",
                    f"score{suffix}",
                    f"correct_proportion_of_all{suffix}",
                )
                .annotate_percentage(
                    f"correct_proportion_of_all{suffix}", f"correct_pct_of_all{suffix}"
                )
            )
            if self.test_type != TestType.GROUP:
                qs = qs.annotate_questionresponses_count(
                    f"skipped_count{suffix}",
                    Q(question__is_practice=False, correctness=Correctness.SKIPPED)
                    & response_q,
                )

        # qs now holds a row for each PartResponse, with a lot of annotations.
        # Some with summations etc. for the whole part,
        # others for groupings of TestQuestions
        return qs.order_by("pk")

    def get_table(self) -> StudentTestResponseTable:
        qs: PartResponseQuerySet = self.data
        part_header = _("%(part_name)s (%(questions_count)s opg.)")
        extra_columns = []
        supercolumns_count = 0

        field_spec: List[Tuple[StrOrPromise, str, str | Callable | None]] = [
            (_("Antal forsøgte"), "responses_count", None)
        ]
        if self.test_type != TestType.GROUP:
            # Kun ved individuelle tests kan læreren springe en opgave over
            field_spec += [
                (_("Antal oversprungne"), "skipped_count", None),
            ]
        field_spec += [
            (_("Antal rigtige"), "correct_count", None),
            (
                _("Antal næsten rigtige"),
                "almost_correct_count",
                # Show '-' for testparts that don't have 'almost correct'
                # responses.
                lambda i, v, s: (
                    getattr(i, f"{v}{s}")
                    if getattr(i, f"questions_with_partially_correct_options{s}") > 0
                    else "-"
                ),
            ),
            (_("Rigtighedsprocent"), "correct_pct_of_answered", "%(value)s %%"),
            (_("Normscore"), "correct_pct_of_all", "%(value)s %%"),
        ]
        row_index = {spec[1]: i for i, spec in enumerate(field_spec)}
        responses_row = row_index["responses_count"]
        correct_row = row_index["correct_count"]
        almost_correct_row = row_index["almost_correct_count"]

        # for partresponse in qs:
        part_pks = set()
        for part in self.get_current_items():
            # part = partresponse.testpart
            key = f"part_{part.pk}"
            part_pks.add(part.pk)

            supercolumn_header = part_header % {
                "part_name": part.localized_name,
                "questions_count": part.questions.filter(is_practice=False).count(),
            }
            question_groups = part.questions.filter(
                is_practice=False
            ).result_groups_map()

            # Figure out which columns to show, including their groupings
            # (grouped columns will be joined in the output table by
            # having a row above with a colspan)
            question_group_items = (
                sorted(question_groups.items(), reverse=True)
                if part.name in REVERSE_SORTED_QUESTION_GROUPS
                else question_groups.items()
            )
            part_columns: List[Tuple[str, Column]] = []
            for group_name, questions in question_group_items:
                column_key = self.group_map[part.pk][group_name]["part_pk_key"]
                # Antal opgaver i denne søjle, som bedømmelsen regnes ud af
                column_questions_count = questions.count()

                assert column_key is not None  # to make mypy happy
                # column_key is e.g "part_42_store_bogstaver" if processing a group,
                # or just "part_42" if processing a whole part
                if group_name is not None:
                    # Get a column header for each column in the group
                    # e.g. "Store Bogstaver (20 opg.)"
                    column_header = part_header % {
                        "part_name": group_name,
                        "questions_count": questions.count(),
                    }
                else:
                    # No supercolumn, column header is just the part name and task count
                    # e.g. "Højtlæsning af ord (30 opg.)
                    column_header = supercolumn_header

                column = StudentTestResultsColumn(
                    verbose_name=column_header,
                    footer_template_name="dysleksi/admin/" "test_response/footer.html",
                    footer_value=partial(
                        lambda part, questions_count, column_values: {
                            "response": self.object,
                            "part": part,
                            "total_answers": column_values[responses_row] or 0,
                            "is_questionnaire": part.questions.filter(
                                is_questionnaire=True
                            ).exists(),
                            "category": CorrectnessCategory.categorize_proportion(
                                (
                                    (
                                        column_values[correct_row]
                                        + (
                                            # This is necessary because this
                                            # column may be "-".
                                            column_values[almost_correct_row]
                                            if type(column_values[almost_correct_row])
                                            is int
                                            else 0
                                        )
                                        * PARTIAL_SCORE
                                    )
                                    / questions_count
                                )
                                if column_values[responses_row] not in (0, None)
                                else None
                            ),
                        },
                        part,
                        column_questions_count,
                    ),
                )

                part_columns.append((column_key, column))

            if len(part_columns) > 1:
                # Columns are grouped, set metadata and apply a supercolumn header
                # containing the part name
                for column_key, column in column_group(
                    supercolumn_header, *part_columns
                ):
                    extra_columns.append((column_key, column))
            else:
                extra_columns.append((key, part_columns[0][1]))

            supercolumns_count += 1

        # If number of columns is not large enough (grouped columns count together as 1)
        # append empty columns to fill the table
        if supercolumns_count < self.get_page_size():
            for i in range(self.get_page_size() - supercolumns_count):
                extra_columns.append((f"empty_{i}", EmptyColumn()))

        data = []
        for label, value_key, value_fmt in field_spec:
            row: Dict[str, int | str | Promise | None] = {"data_category": label}
            answered_part_pks: Set[int] = set()
            for item in qs:  # Each item is an annotated PartResponse
                part_pk = item.testpart.pk
                answered_part_pks.add(part_pk)
                for group_dict in self.group_map[part_pk].values():
                    # `column_key` is "" for non-grouped columns,
                    # and the shortened key for grouped columns
                    item_key = group_dict["part_pk_key"]
                    assert item_key is not None  # To make mypy happy
                    # `item_key` corresponds to a table column key
                    # extract value from queryset row
                    suffix = group_dict["key_suffix"]
                    # value_key is e.g. "correct_count",
                    # and suffix is e.g. "_store_bogstaver"
                    if callable(value_fmt):
                        value = value_fmt(item, value_key, suffix)
                    else:
                        value = getattr(item, f"{value_key}{suffix}")
                    if type(value_fmt) is str:
                        # format as necessary, e.g. append a "%" sign
                        value = value_fmt % {"value": value}
                    row[item_key] = value
            for pk in part_pks.difference(answered_part_pks):
                for group_dict in self.group_map[pk].values():
                    item_key = group_dict["part_pk_key"]
                    assert item_key is not None  # To make mypy happy
                    row[item_key] = None
            data.append(row)
        return StudentTestResponseTable(data=data, extra_columns=extra_columns)

    def get_plot_data(self) -> List[int]:
        data = []
        group_map = self.group_map
        for partresponse in self.data:
            for group_dict in group_map[partresponse.testpart.pk].values():
                suffix = group_dict["key_suffix"]
                data.append(getattr(partresponse, f"correct_pct_of_all{suffix}"))
        return data

    def get_part_names(self) -> Dict[int, Tuple[str, List[str | None], bool]]:
        answered_parts = set(
            self.object.partresponses.filter(
                testpart__in=self.get_current_items()
            ).values_list("testpart__pk", flat=True)
        )
        return {
            part.pk: (
                part.localized_name,
                part.questions.result_groups_names(),
                part.pk in answered_parts,
            )
            for part in self.get_current_items()
        }

    def get_export_title(self) -> str:
        return _("Elevrapport for %(name)s (%(test_name)s)") % {
            "name": self.object.student.get_full_name(),
            "test_name": self.object.assignment.test.name,
        }

    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get("only_table") == "true":
            return HttpResponse(context["table"].as_html(self.request))
        else:
            return super().render_to_response(context, **response_kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "request": self.request,
                "table": self.get_table(),
                "CorrectnessCategories": CorrectnessCategory.pk_map(),
                "pagination": self.get_pagination(),
                "plot": self.get_plot_data(),
                "part_names": self.get_part_names(),
                "reverse_sorted_groups": REVERSE_SORTED_QUESTION_GROUPS,
            }
        )
        self.add_navigation_context(context, None, self.object.assignment)
        context["assignment"] = self.object.assignment
        return context


class PartResponseView(
    GroupRequiredMixin,
    ObjectPermissionsMixin,
    PaginationMixin,
    NavigationMixin,
    DetailViewLogMixin,
    DetailView,
):
    # Results view of as Student's responses to a single TestPart
    model = PartResponse
    template_name = "dysleksi/admin/part_response/group/detail.html"
    groups_required = [TEACHERS, TEST_LEADERS]

    def get_object(self, queryset=...):
        qs = (
            PartResponse.objects.filter(
                testresponse__assignment=self.kwargs["assignment_pk"],
                testpart=self.kwargs["testpart_pk"],
                testresponse=self.kwargs["testresponse_pk"],
            )
            .annotate_questionresponses_count(
                "responses_count", Q(question__is_practice=False)
            )
            .annotate_questions_count("questions_count", Q(is_practice=False))
            .annotate_questionresponses_count(
                "almost_correct_count",
                Q(question__is_practice=False, correctness=Correctness.PARTIAL),
            )
            .annotate_questionresponses_count(
                "correct_count",
                Q(question__is_practice=False, correctness=Correctness.CORRECT),
            )
            .annotate_proportion(
                "questions_count", "responses_count", "responses_proportion"
            )
            .annotate_percentage("responses_proportion", "responses_pct")
            .annotate_proportion(
                "responses_count", "correct_count", "correct_proportion"
            )
            .annotate_proportion(
                "responses_count", "almost_correct_count", "almost_correct_proportion"
            )
            .annotate_percentage("correct_proportion", "correct_pct")
            .annotate_percentage("almost_correct_proportion", "almost_correct_pct")
            .annotate_question_sum_answer_time(
                "total_answer_time", Q(question__is_practice=False)
            )
            .annotate_question_average_answers_per_minute(
                "responses_count", "total_answer_time", "answers_per_minute"
            )
        )
        object = qs.first()
        if object is None:
            raise Http404(
                "No %s matches the given query." % PartResponse._meta.object_name
            )
        self.test_permissions(object)
        return object

    @cached_property
    def part(self):
        return self.object.testpart

    def get_question_qs(self) -> QuerySet[TestQuestion]:
        return self.part.questions.filter(is_practice=False)

    def get_question_qs_annotations(self) -> Dict[str, BaseExpression]:
        annotations: Dict[str, BaseExpression] = {}
        if len(self.part.answer_wordlength_data_ranges) or len(
            self.part.answer_wordcount_data_ranges
        ):  # pragma: no branch
            annotations["challenge_text"] = Coalesce(
                F("challenge__text"),
                Subquery(
                    PossibleAnswer.objects.filter(
                        question=OuterRef("pk"),
                        correctness=Correctness.CORRECT,
                    ).values("resource__text"),
                    output_field=CharField(),
                ),
            )
            annotations["challenge_text_length"] = Length("challenge_text")
        if len(self.part.answer_wordcount_data_ranges):  # pragma: no branch
            annotations["challenge_word_count"] = ExpressionWrapper(
                # Count the number of words by
                # number_of_letters - number_of_letters_without_spaces + 1
                F("challenge_text_length")
                - Length(Replace("challenge_text", Value(" "), Value("")))
                + Value(1),
                output_field=IntegerField(),
            )
        return annotations

    def get_question_qs_aggregations(self) -> Dict[str, Aggregate]:
        aggregations: Dict[str, Aggregate] = {}
        for lower, upper in self.part.answer_wordlength_data_ranges:
            q = Q()
            if lower is not None:
                q &= Q(challenge_text_length__gte=lower)
            if upper is not None:
                q &= Q(challenge_text_length__lte=upper)
            aggregations[f"challenge_text_length__{lower}_{upper}__questions"] = Count(
                "id", filter=q
            )
        for lower, upper in self.part.answer_wordcount_data_ranges:
            q = Q()
            if lower is not None:
                q &= Q(challenge_word_count__gte=lower)
            if upper is not None:
                q &= Q(challenge_word_count__lte=upper)
            aggregations[f"challenge_word_count__{lower}_{upper}__questions"] = Count(
                "id", filter=q
            )
        return aggregations

    def get_questions_aggregated_data(self) -> Dict[str, Any]:
        question_qs = self.get_question_qs()
        aggregations = self.get_question_qs_aggregations()
        if aggregations:
            annotations = self.get_question_qs_annotations()
            if annotations:  # pragma: no branch
                question_qs = question_qs.annotate(**annotations)
            return question_qs.aggregate(**aggregations)
        return {}

    def get_questionresponse_qs(self) -> QuerySet[QuestionResponse]:
        return self.object.questionresponses.filter(question__is_practice=False)

    def get_questionresponse_qs_annotations(self) -> Dict[str, BaseExpression]:
        annotations: Dict[str, BaseExpression] = {}
        if self.part.answer_time_data_breakdown_ranges:
            annotations["submitted_after"] = ExpressionWrapper(
                F("submitted_at") - F("partresponse__started_at"),
                output_field=DurationField(),
            )
        if (
            self.part.answer_wordlength_data_ranges
            or self.part.answer_wordcount_data_ranges
        ):
            annotations["challenge_text"] = Coalesce(
                F("question__challenge__text"),
                Subquery(
                    PossibleAnswer.objects.filter(
                        question=OuterRef("question__pk"),
                        correctness=Correctness.CORRECT,
                    ).values("resource__text"),
                    output_field=CharField(),
                ),
            )
            annotations["challenge_text_length"] = Length("challenge_text")
        if self.part.answer_wordcount_data_ranges:
            annotations["challenge_word_count"] = ExpressionWrapper(
                # Count the number of words by
                # number_of_letters - number_of_letters_without_spaces + 1
                F("challenge_text_length")
                - Length(Replace("challenge_text", Value(" "), Value("")))
                + Value(1),
                output_field=IntegerField(),
            )
        return annotations

    def get_questionresponse_qs_aggregations(self) -> Dict[str, Aggregate]:
        aggregations: Dict[str, Aggregate] = {}
        for lower, upper in self.part.answer_time_data_breakdown_ranges:
            q = Q(correctness=Correctness.CORRECT)
            if lower is not None:
                q &= Q(submitted_after__gt=timedelta(minutes=lower))
            if upper is not None:
                q &= Q(submitted_after__lt=timedelta(minutes=upper))
            aggregations[f"time_slot__{lower}_{upper}__correct"] = Count("id", filter=q)
        for lower, upper in self.part.answer_wordlength_data_ranges:
            q = Q(correctness=Correctness.CORRECT)
            if lower is not None:
                q &= Q(challenge_text_length__gte=lower)
            if upper is not None:
                q &= Q(challenge_text_length__lte=upper)
            aggregations[f"challenge_text_length__{lower}_{upper}__correct"] = Count(
                "id", filter=q
            )
        for lower, upper in self.part.answer_wordcount_data_ranges:
            q = Q(correctness=Correctness.CORRECT)
            if lower is not None:
                q &= Q(challenge_word_count__gte=lower)
            if upper is not None:
                q &= Q(challenge_word_count__lte=upper)
            aggregations[f"challenge_word_count__{lower}_{upper}__correct"] = Count(
                "id", filter=q
            )

        if self.part.show_answer_time_statistics:
            # The time each answer took the student, as reported by their device
            aggregations["total_answer_time"] = Sum("finished_after")
            aggregations["average_answer_time"] = Avg("finished_after")

        return aggregations

    def get_questionresponses_aggregated_data(self) -> Dict[str, Any]:
        questionresponse_qs = self.get_questionresponse_qs()
        aggregations = self.get_questionresponse_qs_aggregations()
        if aggregations:
            annotations = self.get_questionresponse_qs_annotations()
            if annotations:  # pragma: no branch
                questionresponse_qs = questionresponse_qs.annotate(**annotations)
            return questionresponse_qs.aggregate(**aggregations)
        return {}

    def get_page_size(self) -> int:
        return settings.QUESTIONRESPONSES_TABLE_SIZE  # type: ignore[misc]

    def get_pagination_buttons_count(self):
        return 5

    def get_items(self):
        def response_field(name):
            return Coalesce(
                Subquery(
                    QuestionResponse.objects.filter(
                        question=OuterRef("pk"),
                        partresponse=self.object,
                    ).values(name),
                    output_field=CharField(),
                ),
                Value(None),
            )

        return (
            self.get_question_qs()
            .annotate(
                row_number=Window(expression=RowNumber(), order_by=F("pk").asc()),
                response_pk=response_field("pk"),
                test_type=response_field(
                    "partresponse__testresponse__assignment__test__test_type"
                ),
                correctness=response_field("correctness"),
                finished_after=response_field("finished_after"),
                answer_option=response_field("answer_option"),
                answer_text=response_field("answer_text"),
                answer_sound=response_field("answer_sound"),
                actual_pronunciation=response_field("actual_pronunciation"),
                note=response_field("note"),
            )
            .order_by("pk")
        )

    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get("only_table") == "true":
            # Return HTML fragment containing only the table itself, wrapped in a form
            # element.
            return self.response_class(
                request=self.request,
                template=["dysleksi/admin/part_response/group/only_table.html"],
                context=context,
                using=self.template_engine,
                **response_kwargs,
            )
        else:
            return super().render_to_response(context, **response_kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        questions_data = self.get_questions_aggregated_data()

        questionresponses_data = self.get_questionresponses_aggregated_data()

        context["questionresponses"] = questionresponses_data

        context["has_almost_correct"] = (
            self.object.testpart.has_partially_correct_answers
        )
        number_to_string = {1: "Et", 2: "To", 3: "Tre", 4: "Fire"}

        if self.part.answer_time_data_breakdown_ranges:
            context["timeslot_table"] = AnswerByTimeResultsTable(
                data=[
                    {
                        "time_slot": (lower, upper),
                        "correct_count": questionresponses_data[
                            f"time_slot__{lower}_{upper}__correct"
                        ],
                    }
                    for lower, upper in self.part.answer_time_data_breakdown_ranges
                ]
            )

        if self.part.answer_wordlength_data_ranges:
            context["wordlength_table"] = ReadingWordLengthResultsTable(
                data=[
                    {
                        "word_length": (
                            f"{lower}-{upper}" if lower != upper else f"{lower}"
                        ),
                        "questions_count": questions_data[
                            f"challenge_text_length__{lower}_{upper}__questions"
                        ],
                        "correct_count": questionresponses_data[
                            f"challenge_text_length__{lower}_{upper}__correct"
                        ],
                    }
                    for lower, upper in self.part.answer_wordlength_data_ranges
                ]
            )

        if self.part.answer_wordcount_data_ranges:
            context["wordcount_table"] = ReadingWordCountResultsTable(
                data=[
                    {
                        "word_count": (
                            f"{lower}-{upper}"
                            if lower != upper
                            else f"{number_to_string[lower]} ord"
                        ),
                        "questions_count": questions_data[
                            f"challenge_word_count__{lower}_{upper}__questions"
                        ],
                        "correct_count": questionresponses_data[
                            f"challenge_word_count__{lower}_{upper}__correct"
                        ],
                    }
                    for lower, upper in self.part.answer_wordcount_data_ranges
                ]
            )

        if self.part.show_answer_time_statistics:
            context["answer_time_table"] = AnswerTimeTable(
                data=[
                    {
                        "metric": _("Totalt tidsforbrug"),
                        "answer_time": questionresponses_data["total_answer_time"],
                    },
                    {
                        "metric": _("Gennemsnitlig svartid"),
                        "answer_time": questionresponses_data["average_answer_time"],
                    },
                ]
            )

        if self.part.show_normscore_speed_plot:
            readingspeedcategory_max = (
                ReadingSpeedCategory.objects.order_by("-upper_proportion_limit")
                .values_list("upper_proportion_limit", flat=True)
                .first()
            )
            result_max = self.object.answers_per_minute
            y_scale = readingspeedcategory_max
            if result_max is not None and result_max > y_scale:
                y_scale = result_max

            context["ReadingSpeedCategories"] = ReadingSpeedCategory.pk_map(
                reverse=True, scale_max=y_scale
            )
            context["CorrectnessCategories"] = CorrectnessCategory.pk_map()
            context["y_scale"] = y_scale
            context["plot"] = [
                (self.object.correct_proportion, self.object.answers_per_minute)
            ]

        # Find ud af hvilken kolonne vi skal vise for "challenge"
        # (billede, tekst eller lyd)
        count_type_qs = (
            self.get_questionresponse_qs()
            .filter(question__is_practice=False)
            .aggregate(
                image=Count(
                    "id",
                    filter=Q(question__challenge__image__isnull=False)
                    & ~Q(question__challenge__image=""),
                ),
                text=Count("id", filter=Q(question__challenge__text__isnull=False)),
                sound=Count(
                    "id",
                    filter=Q(question__challenge__sound__isnull=False)
                    & ~Q(question__challenge__sound=""),
                ),
                teacher_judged=Count(
                    "id",
                    filter=Q(
                        question__possible_answers__resource__text__in=("true", "false")
                    ),
                ),
                multiple_match=Count(
                    "id",
                    filter=Q(
                        question__question_type=QuestionType.MULTIPLE_CHOICE_MATCH
                    ),
                ),
            )
        )
        if count_type_qs["teacher_judged"] > 0:
            show_type = max(("image", "sound"), key=lambda t: count_type_qs[t])
        elif count_type_qs["multiple_match"] > 0:
            show_type = None
        else:
            show_type = max(count_type_qs, key=lambda t: count_type_qs[t])
        if show_type is not None and count_type_qs[show_type] == 0:
            show_type = None

        exclude_columns = [
            f"challenge_{x}" for x in ("image", "text", "sound") if x != show_type
        ]
        if count_type_qs["teacher_judged"] == 0 or count_type_qs["text"] == 0:
            exclude_columns.append("challenge_sentence")
        if self.object.testresponse.assignment.test.test_type == TestType.GROUP:
            exclude_columns.append("note")
        # Any answer to a questionnaire is correct
        is_questionnaire = self.object.testpart.questions.filter(
            is_questionnaire=True
        ).exists()
        if is_questionnaire:
            exclude_columns.append("correct_answer")

        context["responses_table"] = QuestionResponsesTable(
            data=self.get_current_items(),
            exclude=exclude_columns,
        )
        if is_questionnaire:
            context["responses_table"].columns["challenge_text"].column.verbose_name = (
                _("Spørgsmål")
            )

        self.add_navigation_context(context, None, self.object.testresponse.assignment)
        context["assignment"] = self.object.testresponse.assignment
        context["is_questionnaire"] = is_questionnaire

        return context


class ClientErrorLogView(View):
    """Receives JavaScript errors and warnings caught in the browser by
    `static/js/error-reporting.js` and writes them to the server log, making
    them visible in the container log for the students' and teachers' devices.
    """

    http_method_names = ["post"]

    # A report is a handful of short strings. Anything substantially larger than
    # that is not something we want in the log.
    max_payload_size = 10000
    max_message_length = 2000
    max_stack_length = 4000

    # Reports for anything but these kinds are logged under "unknown", as the
    # kind ends up in the log message.
    kinds = (
        "uncaught",
        "unhandledrejection",
        "console.error",
        "console.warn",
        "limit",
    )

    # Kinds that are not errors, and are logged at warning level instead
    warning_kinds = ("console.warn",)

    def post(self, request, *args, **kwargs) -> HttpResponse:
        if len(request.body) > self.max_payload_size:
            return HttpResponse(status=413)
        try:
            payload = json.loads(request.body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return HttpResponse(status=400)
        if not isinstance(payload, dict):
            return HttpResponse(status=400)

        report = self.format_report(payload)
        if payload.get("kind") in self.warning_kinds:
            client_error_logger.warning(report)
        else:
            client_error_logger.error(report)
        return HttpResponse(status=204)

    def field(self, payload: dict, name: str, max_length: int) -> str | None:
        value = payload.get(name)
        if value is None:
            return None
        return str(value)[:max_length]

    def format_report(self, payload: dict) -> str:
        kind = payload.get("kind")
        user = self.request.user
        lines = [
            "{kind} [user={user}] [page={page}] {message}".format(
                kind=kind if kind in self.kinds else "unknown",
                user=user.username if user.is_authenticated else "anonymous",
                page=self.field(payload, "url", 500) or "?",
                message=self.field(payload, "message", self.max_message_length) or "",
            )
        ]
        source = self.field(payload, "source", 500)
        if source:
            lines.append(f"    at {source}")
        stack = self.field(payload, "stack", self.max_stack_length)
        if stack:
            lines.extend(f"    {line.strip()}" for line in stack.splitlines())
        user_agent = self.field(payload, "user_agent", 500)
        if user_agent:
            lines.append(f"    user agent: {user_agent}")
        return "\n".join(lines)


class QuestionResponseUpdateView(GroupRequiredMixin, ObjectPermissionsMixin, View):
    def post(self, request, *args, **kwargs):
        pk = self.request.POST.get("pk")
        attr = self.request.POST.get("attr")
        value = self.request.POST.get("value")

        if attr not in ["note", "actual_pronunciation"]:
            return HttpResponseBadRequest("attr %r is not allowed" % attr)

        try:
            obj = QuestionResponse.objects.get(pk=pk)
        except QuestionResponse.DoesNotExist:
            raise Http404(f"QuestionResponse {pk} does not exist")
        else:
            self.test_permissions(obj)
            old_value = getattr(obj, attr)
            setattr(obj, attr, value)
            update_fields = [attr]
            correct_answer = None
            if attr == "actual_pronunciation" and value != old_value:
                # Re-assess whether student's answer was actually correct
                challenge = obj.question.challenge
                if challenge is not None and challenge.text is not None:
                    is_correct = value.lower() == challenge.text.lower()
                    obj.correctness = (
                        Correctness.CORRECT if is_correct else Correctness.WRONG
                    )
                    update_fields += ["correctness"]
                    correct_answer = challenge.text
            obj.save(update_fields=update_fields)
            return JsonResponse(
                {"correctness": obj.correctness, "correct_answer": correct_answer}
            )


class QuestionResponseAnswerSoundDetail(
    GroupRequiredMixin, ObjectPermissionsMixin, DetailView
):
    model = QuestionResponse

    def render_to_response(self, context, **response_kwargs):
        try:
            with self.object.answer_sound.open() as content:
                return HttpResponse(
                    content=content,
                    content_type="application/octet-stream",
                )
        except ValueError:
            # "The 'answer_sound' attribute has no file associated with it."
            raise Http404(f"No `answer_sound` for question response {self.object.pk}")


class ConsentStart(DetailView):
    template_name = "dysleksi/consent/start.html"
    model = ConsentRequest

    def get(self, request, *args, **kwargs):
        # End any previous login/session, in case user is logged in under a different
        # identity.
        logout(request)
        # Store "return URL" in session. This is read by
        # `login.views.DysleksiOIDCAuthenticationCallbackView` upon a successful login
        # using OIDC (MitID.)
        consent_request = self.get_object()
        consent_return_url = reverse(
            "dysleksi:consent_confirm",
            kwargs={"pk": consent_request.pk},
        )
        self.request.session["oidc_login_next_consent"] = consent_return_url
        self.request.session.save()
        response = super().get(request, *args, **kwargs)
        # Store "return URL" in cookie as weel (for "django" logins)
        response.set_cookie(
            "back",
            consent_return_url,
            secure=True,
            httponly=True,
            samesite="None",
        )
        return response


class ConsentConfirm(GroupRequiredMixin, ObjectPermissionsMixin, UpdateView):
    template_name = "dysleksi/consent/confirm.html"
    model = ConsentRequest
    form_class = ConsentForm
    groups_required = [PARENTS_OR_GUARDIANS]

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.consent_request = self.get_object()

    def get(self, request, *args, **kwargs):
        # Check if we already have a consent response for this consent request
        try:
            self.consent_request.response
        except ConsentResponse.DoesNotExist:
            return super().get(request, *args, **kwargs)
        else:
            return redirect(self.get_success_url())

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["consent_request"] = self.consent_request
        form_kwargs["given_by"] = self.request.user
        return form_kwargs

    def form_valid(self, form):
        self.request.session["consent_just_given"] = True
        self.request.session.save()
        return super().form_valid(form)

    def get_success_url(self):
        consent_response = getattr(self, "object", self.consent_request.response)
        return reverse("dysleksi:consent_done", kwargs={"pk": consent_response.pk})

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        context_data["person"] = self.consent_request.test_person
        return context_data


class ConsentDone(GroupRequiredMixin, ObjectPermissionsMixin, DetailView):
    template_name = "dysleksi/consent/done.html"
    context_object_name = "consent_response"
    model = ConsentResponse
    groups_required = [PARENTS_OR_GUARDIANS]

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        context_data["consent_just_given"] = self.request.session.get(
            "consent_just_given", False
        )
        return context_data


class CPRPersonJSONEncoder(DjangoJSONEncoder):
    def default(self, obj):
        if isinstance(obj, CPRPerson):
            return asdict(obj)
        return super().default(obj)  # pragma: no cover


class Select2CPRSearchView(GroupRequiredMixin, CPRLookupMixin, AutoResponseView):
    groups_required = [TEST_LEADERS]

    def get(self, request, *args, **kwargs):
        if self.user_is_permitted_via_group(request.user):
            term = request.GET.get("term")
            # Return JSON response on the form described here:
            # `https://django-select2.readthedocs.io/en/stable/django_select2.html
            # #django_select2.views.AutoResponseView.get`.
            results = [
                {
                    "text": f"{result.name} ({result.cpr})",
                    "id": result.cpr,
                    "parents": result.parents,
                    "dob": result.dob,
                    "consent_required": result.consent_required,
                    "class": result.klasse,
                    "institution": result.institution,
                    "municipality": result.municipality,
                }
                for result in self._search(term)
            ]
            return JsonResponse(
                {
                    "results": results[:20],
                    "more": False,
                },
                encoder=CPRPersonJSONEncoder,
            )
        else:
            raise PermissionDenied()
