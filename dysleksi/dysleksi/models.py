# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
import base64
import logging
import mimetypes
import os
import re
import sys
import uuid
from base64 import b64decode
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from functools import partial
from io import BytesIO
from math import floor
from random import randint
from typing import Any, Dict, List, Self, Tuple

from django.conf import settings
from django.contrib.auth.models import AbstractUser, Group
from django.contrib.postgres.aggregates import BoolAnd, BoolOr
from django.contrib.postgres.fields import DateTimeRangeField
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.base import ContentFile
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import (
    Case,
    Count,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Q,
    QuerySet,
    Sum,
    TextChoices,
    Value,
    When,
    Window,
)
from django.db.models.expressions import Exists, OuterRef, Subquery
from django.db.models.functions import Cast, Coalesce, Concat, NullIf, RowNumber
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.http import int_to_base36
from django.utils.translation import get_language, gettext
from django.utils.translation import gettext_lazy as _
from integrations.eboks.client import EboksClient, MessageFailureException
from lxml import etree
from simple_history.models import HistoricalRecords
from simple_history.utils import bulk_create_with_history, bulk_update_with_history

from dysleksi.exceptions import MissingIdException

# Do not change these values;
# they are present in the database as Group names, and rows are searched for by these
TEACHERS = "Lærere"
STUDENTS = "Elever"
READING_SUPERVISORS = "Læsevejledere"
TEST_LEADERS = "Testledere"
TEST_PERSONS = "Testpersoner"
PARENTS_OR_GUARDIANS = "Forældre/værger"

# Adults and children are given different questionnaires in the dyslexia test
DYSLEXIA_TEST_ADULT = "Dysleksitest (voksen)"
DYSLEXIA_TEST_CHILD = "Dysleksitest (barn)"

logger = logging.getLogger(__name__)


class Proxy:
    # Wraps an object and applies extra properties to the wrapper
    # The Proxy acts like the wrapped object,
    # but can have additional methods and attributes
    def __init__(self, wrapped, **kwargs):
        self.wrapped = wrapped
        # Set additional attributes and methods on the Proxy
        for key, value in kwargs.items():
            setattr(self, key, value)

    def __getattr__(self, attr):
        # Called when trying to get an attribute on the proxy that wasn't found
        # (i.e. not in kwargs to the constructor)
        # Look in wrapped object
        return getattr(self.wrapped, attr)


class InstructionAction(TextChoices):
    SHOW = "show"
    HIDE = "hide"
    FADE_IN = "fadeIn"
    FADE_OUT = "fadeOut"
    SHOW_FADED = "showFaded"
    PLAY_SOUND = "playSound"
    HIGHLIGHT = "highlight"
    EXPLICIT_HIGHLIGHT = "explicitHighlight"
    SELECT = "select"
    DESELECT = "deselect"
    MAKE_BUTTON_ANGRY = "makeButtonAngry"
    MAKE_BUTTON_HAPPY = "makeButtonHappy"
    SET_TEXT = "setText"
    SET_BUTTON_SOUND_ONCE = "setButtonSoundOnce"
    SET_REPEAT_BUTTON_DESTINATION = "setRepeatButtonDestination"
    CLICK_BUTTON = "clickButton"
    SET_MARKER = "setMarker"
    ADD_TEXT = "addText"
    REMOVE_TEXT = "removeText"


class Correctness(models.TextChoices):
    CORRECT = "correct"
    PARTIAL = "partial"
    WRONG = "wrong"
    SKIPPED = "skipped"


# A partially correct answer counts as a half-correct answer
# Change this to "1" if a partially correct answer should count the same as a fully
# correct answer
PARTIAL_SCORE = 0.5


class QuestionType(TextChoices):
    MULTIPLE_CHOICE = "multiple_choice"
    MULTIPLE_CHOICE_WITH_DISPLAY_FIELD = "multiple_choice_with_display_field"
    MULTIPLE_CHOICE_MATCH = "multiple_choice_match"
    FREE_TEXT = "free_text"
    NO_INPUT_REQUIRED = "no_input_required"


class TestType(TextChoices):
    INDIVIDUAL = "individual"
    GROUP = "group"
    DYSLEXIA = "dyslexia"


class Gender(TextChoices):
    FEMALE = "female", _("Piger")
    MALE = "male", _("Drenge")
    UNKNOWN = "unknown", _("Ukendt")


GRADES = (1, 2, 3)
TEST_PERIODS = ("midt", "slut")


def test_package_name(grade: int, period: str) -> str:
    return f"{period} {grade}. klasse".capitalize()


class TestAssignmentStatus(TextChoices):
    PLANNED = "planned", _("Planlagt")
    IN_PROGRESS = "in_progress", _("I gang")
    COMPLETED = "completed", _("Gennemført")
    CANCELLED = "cancelled", _("Afbrudt")


class ClassTestStatus(TextChoices):
    NONE = "none", _("Ingen tests")
    OPEN = "open", _("Åben")
    LOCKED = "locked", _("Gennemført")


class TestResultStatus(TextChoices):
    APPROVED = "approved", _("Godkendt")
    REJECTED = "rejected", _("Afvist")


class User(AbstractUser):
    history = HistoricalRecords()

    cpr = models.BigIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(101000000), MaxValueValidator(3112999999)],
        db_index=True,
        verbose_name=_("CPR"),
        unique=True,
    )

    uniid = models.CharField(
        null=True,
        blank=True,
        unique=True,
        verbose_name=_("UniLogin UniID"),
        max_length=100,
    )

    @cached_property
    def group_names(self) -> List[str]:
        if self.pk:
            return list(self.groups.values_list("name", flat=True))
        return []

    def has_group(self, name: str) -> bool:
        return name in self.group_names

    @cached_property
    def user_type(self) -> str:
        if self.is_superuser:
            return "Administrator"
        if self.is_reading_supervisor:
            return "Læsevejleder"
        if self.is_teacher:
            return "Lærer"
        if self.is_test_leader:
            return "Testleder"
        if self.is_test_person:
            return "Testperson"
        if self.is_student:
            return "Elev"
        if self.is_parent_or_guardian:
            return "Forældre/værge"
        return "Ukendt brugertype"

    @cached_property
    def is_teacher(self):
        return self.has_group(TEACHERS)

    @cached_property
    def is_reading_supervisor(self):
        return self.has_group(READING_SUPERVISORS)

    @cached_property
    def is_student(self):
        return self.has_group(STUDENTS)

    @cached_property
    def is_test_leader(self):
        return self.has_group(TEST_LEADERS)

    @cached_property
    def is_test_person(self):
        return self.has_group(TEST_PERSONS)

    @cached_property
    def is_parent_or_guardian(self):
        return self.has_group(PARENTS_OR_GUARDIANS)

    @cached_property
    def cpr_formatted(self) -> str | None:
        if self.cpr:
            return f"{self.cpr:010d}"
        else:
            return None

    def __str__(self) -> str:
        return (
            f"{' '.join(filter(None, [self.first_name, self.last_name]))} "
            f"(type={self.user_type}, pk={self.pk})"
        )

    def subclass_instance(self) -> "User":
        # Læsevejledere are also in the TEACHERS group, so they must be
        # checked before teachers
        if self.is_reading_supervisor:
            return ReadingSupervisor.objects.get_or_create(user_ptr=self)[0]
        elif self.is_teacher:
            return Teacher.objects.get_or_create(user_ptr=self)[0]
        elif self.is_test_leader:
            return TestLeader.objects.get_or_create(user_ptr=self)[0]
        elif self.is_test_person:
            return TestPerson.objects.get(user_ptr=self)
        elif self.is_student:
            return Student.objects.get_or_create(user_ptr=self)[0]
        elif self.is_parent_or_guardian:
            return ParentOrGuardian.objects.get_or_create(user_ptr=self)[0]
        return self


class PermissionsQuerySet(QuerySet):
    class Meta:
        abstract = True

    @property
    def model_name(self):
        raise NotImplementedError  # pragma: no cover

    def permission_name(self, action: str) -> str:
        return f"dysleksi.{action}_{self.model_name}".lower()

    def filter_user_permissions(self, user: User, action: str) -> QuerySet:
        if user.is_anonymous or not user.is_active:
            return self.none()
        if user.is_superuser:
            return self
        if user.has_perm(self.permission_name(action), None):
            logger.debug(
                "user %s has class-level permissions to class %s",
                user.username,
                self.model_name,
            )
            # User has permission for all instances through
            # the standard Django permission system
            return self

        qs1 = self.filter_user_object_permissions(user, action)
        if qs1 is not None:
            pks = [str(x) for x in qs1.values_list("pk", flat=True)]
            logger.debug(
                "user %s has object-level permissions to items [%s] of class %s",
                user.username,
                ",".join(pks),
                self.model_name,
            )
            # User has permission to these specific instances
            return qs1
        return self.none()

    def filter_user_object_permissions(self, user: User, action: str) -> QuerySet:
        # Override in subclasses as needed
        return self.none()  # pragma: no cover

    def get(self, *args, **kwargs):
        object = super().get(*args, **kwargs)
        return object


class PermissionsMixin:
    def has_permission(self, user: User, action: str) -> bool:
        if user.is_anonymous or not user.is_active:
            return False
        if user.is_superuser:
            return True
        manager: PermissionsQuerySet = (
            self.__class__.objects  # type: ignore[attr-defined]
        )
        model_name = self._meta.model_name  # type: ignore[attr-defined]
        if user.has_perm(manager.permission_name(action), None):
            # User has permission for all instances through
            # the standard Django permission system
            logger.debug(
                "user %s has class-level permissions to class %s",
                user.username,
                model_name,
            )
            return True
        if self.has_object_permission(user, action):
            # User has permission to this specific instance
            logger.debug(
                "user %s has object-level permissions to item %d of class %s",
                user.username,
                self.pk,  # type: ignore[attr-defined]
                model_name,
            )
            return True
        return False

    def has_object_permission(self, user: User, action: str) -> bool:
        # Use implementation in QuerySet
        # override in subclass if you need something else
        manager: PermissionsQuerySet = (
            self.__class__.objects  # type: ignore[attr-defined]
        )
        return (
            manager.filter(pk=self.pk)  # type: ignore[attr-defined]
            .filter_user_permissions(user, action)
            .exists()
        )


class Institution(models.Model):
    name = models.CharField(
        max_length=100,
        db_index=True,
    )
    number = models.CharField(
        max_length=10,
        unique=True,
        db_index=True,
    )


class StudentQuerySet(PermissionsQuerySet):
    @property
    def model_name(self):
        return "Student"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            # A læsevejleder sees every student at the schools they are linked to
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(institution__in=institutions)
        if user.is_teacher:
            return self.filter(
                institution=user.institution,  # type: ignore[attr-defined]
                classes__teachers=user,
            )
        return self.none()


class Student(PermissionsMixin, User):
    objects = StudentQuerySet.as_manager()  # type: ignore

    history = HistoricalRecords()

    institution = models.ForeignKey(
        Institution,
        null=True,
        on_delete=models.CASCADE,
        related_name="students",
    )

    is_student = True
    is_teacher = False
    is_reading_supervisor = False

    @property
    def gender(self) -> Gender:
        if self.cpr is None:
            return Gender.UNKNOWN
        # The last digit of a CPR number is even for women and odd for men
        return Gender.FEMALE if self.cpr % 2 == 0 else Gender.MALE

    @cached_property
    def main_class(self) -> "Class | None":
        try:
            return self.classes.get(is_main=True)
        except Class.DoesNotExist:
            return None

    class Meta:
        verbose_name = _("elev")
        verbose_name_plural = _("elever")


@receiver(post_save, sender=Student)
def on_update_student(sender, instance: Student, created: bool, **kwargs):
    if created:  # pragma: no branch
        instance.groups.add(Group.objects.get(name=STUDENTS))


class Teacher(User):
    history = HistoricalRecords()

    institution = models.ForeignKey(
        Institution,
        null=True,
        on_delete=models.CASCADE,
        related_name="teachers",
    )

    is_student = False
    is_teacher = True
    is_reading_supervisor = False

    @property
    def accessible_classes(self) -> "QuerySet[Class]":
        return self.classes.filter(is_main=True)

    @property
    def accessible_assignments(self) -> "QuerySet[TestAssignment]":
        return TestAssignment.objects.filter_user_object_permissions(self, "view")

    class Meta:
        verbose_name = _("lærer")
        verbose_name_plural = _("lærere")


@receiver(post_save, sender=Teacher)
def on_update_teacher(sender, instance: Teacher, created: bool, **kwargs):
    if created:  # pragma: no branch
        instance.groups.add(Group.objects.get(name=TEACHERS))


class ReadingSupervisor(User):

    institutions = models.ManyToManyField(
        Institution,
        related_name="reading_supervisors",
    )

    is_student = False
    # A reading supervisor is like a teacher. Just with access to all classes
    is_teacher = True
    is_reading_supervisor = True

    @property
    def accessible_classes(self) -> "QuerySet[Class]":
        return Class.objects.filter(institution__in=self.institutions.all())

    @property
    def accessible_assignments(self) -> "QuerySet[TestAssignment]":
        return TestAssignment.objects.filter_user_object_permissions(self, "view")


@receiver(post_save, sender=ReadingSupervisor)
def on_update_reading_supervisor(
    sender, instance: ReadingSupervisor, created: bool, **kwargs
):
    if created:  # pragma: no branch
        instance.groups.add(Group.objects.get(name=TEACHERS))
        instance.groups.add(Group.objects.get(name=READING_SUPERVISORS))


class TestLeader(User):
    is_student = False
    is_teacher = False
    is_reading_supervisor = False
    is_test_leader = True
    is_test_person = False
    is_parent_or_guardian = False

    class Meta:
        verbose_name = _("testleder")
        verbose_name_plural = _("testledere")


@receiver(post_save, sender=TestLeader)
def on_update_test_leader(sender, instance: TestLeader, created: bool, **kwargs):
    if created:  # pragma: no branch
        instance.groups.add(Group.objects.get(name=TEST_LEADERS))


class TestPerson(Student):
    """A participant of the dyslexia test. Takes the test like a student does"""

    is_test_leader = False
    is_test_person = True
    is_parent_or_guardian = False

    class Meta:
        verbose_name = _("testperson")
        verbose_name_plural = _("testpersoner")

    def requires_consent_for(self, test: "Test") -> bool:
        return True  # TODO: implement logic


@receiver(post_save, sender=TestPerson)
def on_update_test_person(sender, instance: TestPerson, created: bool, **kwargs):
    if created:  # pragma: no branch
        instance.groups.add(
            Group.objects.get(name=STUDENTS), Group.objects.get(name=TEST_PERSONS)
        )


class ParentOrGuardian(User):
    is_student = False
    is_teacher = False
    is_reading_supervisor = False
    is_test_leader = False
    is_test_person = False
    is_parent_or_guardian = True

    class Meta:
        verbose_name = _("forælder/værge")
        verbose_name_plural = _("forældre/værger")


@receiver(post_save, sender=ParentOrGuardian)
def on_update_parent_or_guardian(
    sender, instance: ParentOrGuardian, created: bool, **kwargs
):
    if created:  # pragma: no branch
        instance.groups.add(Group.objects.get(name=PARENTS_OR_GUARDIANS))


class ClassQuerySet(PermissionsQuerySet):

    def current(self):
        today = date.today()
        return self.filter(
            school_year_start=today.year if today.month >= 7 else today.year - 1
        )

    @property
    def model_name(self):
        return "Class"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            # A læsevejleder sees every class at the schools they are linked to
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(institution__in=institutions)
        if user.is_teacher:
            return self.filter(
                institution=user.institution,  # type: ignore[attr-defined]
                teachers=user,
            )
        return self.none()

    def annotate_test_status(self):
        return self.annotate(
            # Add "internal" annotations used by the `test_status` annotation
            _assignment_count=Count("testassignment__pk"),
            _all_assignments_completed=BoolAnd("testassignment__responses__completed"),
            # Add the `test_status` annotation itself
            test_status=Case(
                When(
                    Q(_assignment_count__gt=0)
                    & Q(
                        Q(_all_assignments_completed__isnull=True)
                        | Q(_all_assignments_completed=Value(False))
                    ),
                    then=Value(ClassTestStatus.OPEN),
                ),
                When(
                    Q(_assignment_count__gt=0)
                    & Q(_all_assignments_completed=Value(True)),
                    then=Value(ClassTestStatus.LOCKED),
                ),
                default=Value(ClassTestStatus.NONE),
            ),
        )


class Class(PermissionsMixin, models.Model):

    objects = ClassQuerySet.as_manager()

    # Changes to class membership are audited too, hence the `m2m_fields`
    history = HistoricalRecords(m2m_fields=["students", "teachers"])

    institution = models.ForeignKey(
        Institution,
        null=True,
        on_delete=models.CASCADE,
        related_name="classes",
    )

    # Bruges til sync med Tabulex
    # vi får id i inddata og skal opdatere det tilsvarende objekt i DB
    group_id = models.CharField(
        max_length=32,
        null=False,
        default="",
        db_index=True,
    )

    school_year_start = models.PositiveSmallIntegerField(
        null=True,
        blank=False,
        default=None,
        verbose_name="Year that this class started",
        db_index=True,
        # F.eks. en nuværende klasse i marts 2026 vil være
        # årgang 2025 - 2026, dvs. dette felt er 2025
        # Klasser lever ikke fra år til år; når et nyt skoleår starter,
        # arbejder vi med nye klasser
    )

    @cached_property
    def school_year_end(self):
        return self.school_year_start + 1

    @cached_property
    def school_year(self) -> str:
        return f"{self.school_year_start} - {self.school_year_end}"

    name = models.CharField(
        max_length=256,
        null=False,
        blank=False,
        default="",
    )

    teachers = models.ManyToManyField(
        Teacher,
        related_name="classes",
    )

    students = models.ManyToManyField(
        Student,
        related_name="classes",
    )

    is_main = models.BooleanField(
        default=False,
    )

    # The level is the "trin" of the class in Tabulex, e.g. "1" for 1. klasse
    #
    # Can also be "DT" for "dagtilbud"
    # or "VU" for "Voksenuddannelse. Therefore this field is a CharField
    #
    # References:
    #
    # https://brugerdatabasen-et.stil.dk/bpi/wsieksport/7?xsd=data-export-common.xsd
    # "Stamklassens/hovedgruppens trin. Skal angives for grupper med groupType
    # "Hovedgruppe" og kun da"
    #
    # https://brugerdatabasen-et.stil.dk/bpi/wsieksport/7?xsd=../../common/v3/common.xsd
    # "DT er dagtilbud, 1 svarer til 1. klassetrin i grundskolen, U1 er første trin på
    # en ungdomsuddannelse, og VU er voksenuddannelse."
    level = models.CharField(
        max_length=5,
        null=True,
        blank=True,
        verbose_name=_("Klassetrin"),
    )

    def __str__(self) -> str:
        return self.name

    class Meta:
        # Tilsammen identificerer disse tre en klasse unikt
        unique_together = ("institution", "group_id", "school_year_start")
        verbose_name = _("klasse")
        verbose_name_plural = _("klasser")


class TestResource(models.Model):
    history = HistoricalRecords()

    name = models.CharField(max_length=200, blank=False, null=False)
    image = models.ImageField(upload_to="images", blank=True, null=True)
    sound = models.FileField(upload_to="sounds", blank=True, null=True)
    text = models.CharField(max_length=200, blank=True, null=True, default=None)
    # The test leader may see a questionnaire in Danish, while the test person always
    # sees the Greenlandic text
    text_da = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        constraints = [
            models.CheckConstraint(
                # Django FileFields (and ImageFields) do not store null values,
                # but empty strings. See https://code.djangoproject.com/ticket/10244
                condition=~models.Q(image="")
                | ~models.Q(sound="")
                | models.Q(text__isnull=False),
                name="image_or_sound_or_text_must_be_set",
            )
        ]
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def get_or_create_many(cls, lookups: list[tuple]) -> dict[tuple, int]:
        candidates: dict[str, list[TestResource]] = defaultdict(list)
        names = {dict(lookup)["name"] for lookup in lookups}
        for existing in cls.objects.filter(name__in=names).order_by("pk"):
            candidates[existing.name].append(existing)

        def find(fields):
            """
            Finds a test-resource given its name and its attributes

            For example:

            >>> fields = {"name": "res1", image : "foo.jpg"}
            >>> find(fields)

            Will loop through all test-resources with name = "res1" and return the first
            one with image = "foo.jpg"

            This function is needed becuase the "name" attribute  on the
            TestResourceis not unique. For example all challenges have
            name = "challenge"
            """
            for candidate in candidates[fields["name"]]:
                if all(getattr(candidate, f) == v for f, v in fields.items()):
                    return candidate
            return None

        resources = {}
        created = []
        for lookup in lookups:
            fields = dict(lookup)
            resource = find(fields)
            if resource is None:
                resource = cls(**fields)
                candidates[resource.name].append(resource)
                created.append(resource)
            resources[lookup] = resource

        bulk_create_with_history(created, cls)

        # Return the primary key for each lookup
        return {lookup: resource.pk for lookup, resource in resources.items()}

    @property
    def localized_text(self) -> str | None:
        if get_language() == "da":
            return self.text_da or self.text
        return self.text

    @property
    def url(self):
        if self.sound:
            return self.sound.url
        elif self.image:
            return self.image.url
        return None


class Test(models.Model):
    history = HistoricalRecords()

    name = models.CharField(max_length=255)

    test_type = models.CharField(
        choices=TestType,
        default=TestType.INDIVIDUAL,
    )

    custom = models.BooleanField(
        default=False,
    )

    def to_json(self, assignment) -> dict:
        """
        Serialize the Test with its parts, questions, and possible answers.
        Returns a Python dict that can be converted to JSON with json.dumps().
        """

        test_data: Dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "test_type": self.test_type,
            "parts": [],
        }

        for part in self.parts.all():
            test_data["parts"].append(part.to_json(assignment))

        return test_data

    def __str__(self) -> str:
        return self.name


class PlannedDateTime(models.Model):
    period = DateTimeRangeField()

    def __str__(self) -> str:
        return str(self.period)


class TestAssignmentQuerySet(PermissionsQuerySet):

    @property
    def model_name(self):
        return "TestAssignment"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            # A læsevejleder sees the assignments of every class and student at
            # the schools they are linked to, plus the ones they created themselves
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(
                Q(teacher=user)
                | Q(klasse__institution__in=institutions)
                | Q(student__institution__in=institutions)
            )
        if user.is_teacher:
            # A teacher sees the assignments they created themselves, plus the ones
            # created for their own classes and students by someone else, such as
            # a læsevejleder
            classes = Class.objects.filter(teachers__pk=user.pk)
            return self.filter(
                Q(teacher=user)
                | Q(klasse__in=classes)
                | Q(student__in=Student.objects.filter(classes__in=classes))
            )
        if user.is_test_leader:
            return self.filter(teacher=user)
        if user.is_student:
            return self.filter(Q(student=user) | Q(klasse__students=user))

    def annotate_school_year(self):
        def school_year(field):
            # Return e.g. "24/25" if `school_year_start` is 2024
            return Concat(
                field - Value(2000),
                Value("/"),
                field - Value(2000) + Value(1),
                output_field=models.CharField(),
            )

        def class_school_year():
            return school_year(F("klasse__school_year_start"))

        def student_school_year():
            return school_year(
                Subquery(
                    self._get_student_class_query().values("school_year_start")[:1]
                )
            )

        return self.annotate(
            school_year=Case(
                When(
                    student_id__isnull=True,
                    then=class_school_year(),
                ),
                When(
                    student__id__isnull=False,
                    then=student_school_year(),
                ),
            ),
        )

    def annotate_class_name(self):
        return self.annotate(
            class_name=Case(
                When(
                    student_id__isnull=True,
                    then=F("klasse__name"),
                ),
                When(
                    student__id__isnull=False,
                    then=Subquery(self._get_student_class_query().values("name")[:1]),
                ),
            ),
        )

    def annotate_status(self):
        return self.annotate(
            # Add "internal" annotation used by the `status` annotation
            _all_completed=BoolAnd("responses__completed"),
            _any_cancelled=BoolOr("responses__cancelled"),
            # Add the `status` annotation itself
            status=Case(
                When(
                    _any_cancelled=Value(True),
                    then=Value(TestAssignmentStatus.CANCELLED),
                ),
                When(
                    # Assignments without a planned date/time are "in progress" from
                    # the moment a teacher opens the test-room.
                    Q(planned_date_time__isnull=True)
                    & (
                        Q(_all_completed=Value(False))
                        | Q(_all_completed=None, start_date_time__isnull=False)
                    ),
                    then=Value(TestAssignmentStatus.IN_PROGRESS),
                ),
                When(
                    # Assignments with a planned date/time are only "in progress" once
                    # at least one result has been collected.
                    Q(planned_date_time__isnull=False) & Q(_all_completed=Value(False)),
                    then=Value(TestAssignmentStatus.IN_PROGRESS),
                ),
                When(
                    _all_completed=Value(True),
                    then=Value(TestAssignmentStatus.COMPLETED),
                ),
                default=Value(TestAssignmentStatus.PLANNED),
            ),
        )

    def annotate_result_status(self):
        return self.annotate(result_status=Value(TestResultStatus.APPROVED))

    def filter_finished(self):
        return self.filter(
            status__in=[TestAssignmentStatus.COMPLETED, TestAssignmentStatus.CANCELLED]
        )

    def _get_student_class_query(self):
        return Class.objects.filter(is_main=True, students=OuterRef("student"))


class TestAssignment(PermissionsMixin, models.Model):
    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(student__isnull=False)
                | models.Q(klasse__isnull=False),
                name="student_or_class_must_be_set",
            )
        ]

    objects = TestAssignmentQuerySet.as_manager()

    history = HistoricalRecords()

    test = models.ForeignKey(
        Test,
        on_delete=models.CASCADE,
        blank=False,
        null=False,
    )

    teacher = models.ForeignKey(
        User,  # Teacher OR ReadingSupervisor
        on_delete=models.CASCADE,
        blank=False,
        null=False,
    )

    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name="assignments",
        blank=True,
        null=True,
    )

    klasse = models.ForeignKey(
        Class,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )

    student_subset = models.ManyToManyField(
        Student,
        related_name="student_subset",
    )
    "Use this relation to assign a test to a subset of students in a given class"

    planned_date_time = models.OneToOneField(
        PlannedDateTime,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )

    # When a teacher last started this test. A test which is only planned has not
    # been started yet.
    start_date_time = models.DateTimeField(
        blank=True,
        null=True,
    )

    completed_date_time = models.DateTimeField(
        blank=True,
        null=True,
    )
    """When was this test assignment completed?"""

    name = models.CharField(
        max_length=200,
        blank=True,
        null=True,
    )

    @property
    def klasse_name(self):
        if self.klasse:
            return self.klasse.name

    def start(self) -> None:
        """Start the test, as when the teacher opens its test-room.

        Starting a test makes it the newest one of its students, so it is the test
        they are invited into while they wait in the lobby.
        """
        self.start_date_time = timezone.now()
        self.save(update_fields=["start_date_time"])

    def end(self) -> None:
        """End the test, as when the teacher clicks "Afslut test".

        Any responses that are still in progress are marked as completed and
        cancelled, which is what makes the test count as "Gennemført" in the
        test overview.
        """

        # Make sure the results page has a response to show, even if the
        # student(s) never answered a single question
        if self.student:
            TestResponse.objects.get_or_create(assignment=self, student=self.student)
            students = [self.student]
        elif self.klasse:
            if self.student_subset.exists():
                students = list(self.student_subset.all())
            else:
                students = list(self.klasse.students.all())
        else:
            return  # pragma: no cover

        for student in students:
            TestResponse.objects.get_or_create(assignment=self, student=student)

        self.responses.filter(completed=False).update(completed=True, cancelled=True)

        self.completed_date_time = timezone.now()
        self.save(update_fields=["completed_date_time"])

    def __str__(self) -> str:
        assignee = self.student or self.klasse
        return f"{self.test.name}/{str(self.teacher)} ({str(assignee)})"

    @cached_property
    def class_for_nav(self):
        if self.klasse is not None:
            return self.klasse
        elif self.student is not None:
            return (
                self.student.classes.filter(is_main=True).first()
                or self.student.classes.first()
            )
        else:
            raise ValueError(  # pragma: no cover
                "cannot get `class_for_nav` for %r" % self
            )

    @cached_property
    def created(self):
        return self.history.earliest("history_date").history_date

    @cached_property
    def can_start(self) -> bool:
        from dysleksi.mixins import CPRPerson

        if self.test.test_type == TestType.DYSLEXIA and self.student is not None:
            # Determine if test leader can start this test.
            # If test person is not yet 18 years old, this requires an accepted consent
            # request/response.
            try:
                cpr_formatted = f"{self.student.cpr:010d}"  # type: ignore[union-attr]
            except (TypeError, ValueError):
                return True
            else:
                cpr_person = CPRPerson(
                    cpr=cpr_formatted,
                    first_name=self.student.first_name,  # type: ignore[union-attr]
                    last_name=self.student.last_name,  # type: ignore[union-attr]
                    parents=[],
                )
                consent_request = getattr(self, "consentrequest", None)
                if cpr_person.consent_required and consent_request is not None:
                    response = getattr(consent_request, "response", None)
                    if response is None:
                        return False
                    else:
                        return response.accepted
                else:
                    return True
        else:
            # Non-dyslexia test assignment can always be started
            return True  # pragma: no cover


class TestPartResultsBreakdownRange(models.Model):
    lower = models.IntegerField(
        null=True,
    )
    upper = models.IntegerField(
        null=True,
    )

    class Meta:
        ordering = [F("lower").asc(nulls_first=True), F("upper").asc(nulls_last=True)]

    @property
    def as_tuple(self) -> Tuple[int | None, int | None]:
        return self.lower, self.upper

    def __str__(self) -> str:
        return str(self.as_tuple)


def sync_rows(model: Any, existing: dict, desired: dict):
    """
    Make the rows in `existing` match the field values in `desired`. Both dicts need to
    be keyed using the same indexers. The keys can be integers or tuples.

    If a row is in `existing` but not in `desired` it is deleted, if it is in both dicts
    it is updated and if it is in `desired` but not in `existing` it is created.
    """

    rows = {}
    created = []
    updated = []
    for key, values in desired.items():
        row = existing.pop(key, None)
        if row is None:
            row = model(**values)
            created.append(row)
        elif any(getattr(row, field) != value for field, value in values.items()):
            for field, value in values.items():
                setattr(row, field, value)
            updated.append(row)
        rows[key] = row

    bulk_create_with_history(created, model)
    if updated:
        fields = {field for values in desired.values() for field in values}
        bulk_update_with_history(updated, model, fields)
    model.objects.filter(pk__in=[row.pk for row in existing.values()]).delete()
    return rows


class TestPart(models.Model):
    history = HistoricalRecords(m2m_fields=["tests"])

    tests = models.ManyToManyField(
        Test,
        related_name="parts",
    )
    name = models.CharField(max_length=255)
    name_kl = models.CharField(max_length=255, blank=True)
    image_url = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Path to static image, e.g. '/static/images/wordreading.png'",
    )

    instructions = models.FileField(upload_to="instructions", blank=True, null=True)
    timeout = models.PositiveIntegerField(
        blank=False,
        null=False,
        help_text="Time to complete testpart, in milliseconds",
    )
    partial_score_after = models.PositiveIntegerField(
        blank=False,
        null=False,
        help_text="Student gets only partial score after this timeout, in milliseconds",
    )
    reminder = models.PositiveIntegerField(
        blank=False,
        null=False,
        default=0,
        help_text="Time after which to play reminder sound, in milliseconds",
    )
    reminder_interval = models.PositiveIntegerField(
        blank=True,
        null=True,
        default=None,
        help_text=(
            "Time between repeats of the reminder sound, in milliseconds. "
            "Leave empty to only play the reminder once"
        ),
    )
    reminder_source = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="reminder_testpart",
    )
    completion_source = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="completion_testpart",
    )
    practice_correct_feedback_source = models.ForeignKey(
        TestResource,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="practice_correct_feedback_testpart",
    )
    practice_wrong_feedback_source = models.ForeignKey(
        TestResource,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="practice_wrong_feedback_testpart",
    )

    show_normscore_speed_plot = models.BooleanField(default=False)
    show_answer_time_statistics = models.BooleanField(default=False)

    answer_time_data_breakdown = models.ManyToManyField(
        TestPartResultsBreakdownRange,
        related_name="answer_time_data_breakdown_parts",
    )
    wordlength_data_breakdown = models.ManyToManyField(
        TestPartResultsBreakdownRange,
        related_name="wordlength_data_breakdown_parts",
    )
    wordcount_data_breakdown = models.ManyToManyField(
        TestPartResultsBreakdownRange,
        related_name="wordcount_data_breakdown_parts",
    )
    order = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Position of the part in its tests. Parts without one come last",
    )

    class Meta:
        ordering = [F("order").asc(nulls_last=True), "pk"]

    def __str__(self) -> str:
        return self.localized_name

    @property
    def localized_name(self) -> str:
        if get_language() == "kl":
            return self.name_kl or self.name
        return self.name

    @cached_property
    def has_partially_correct_answers(self) -> bool:
        return PossibleAnswer.objects.filter(
            question__part=self,
            correctness=Correctness.PARTIAL,
        ).exists()

    def to_json(self, assignment):

        def url_or_none(resource: TestResource | None) -> str | None:
            return resource.url if resource else None

        part_data: dict = {
            "id": self.id,
            "name": self.localized_name,
            # For the debug buttons, which are always in Danish
            "name_da": self.name,
            "image": self.image_url,
            "instructions_url": (self.instructions.url if self.instructions else None),
            "timeout": self.timeout,
            "partial_score_after": self.partial_score_after,
            "practice": [],
            "questions": [],
            "completion_source": url_or_none(self.completion_source),
            "practice_correct_feedback_source": url_or_none(
                self.practice_correct_feedback_source
            ),
            "practice_wrong_feedback_source": url_or_none(
                self.practice_wrong_feedback_source
            ),
            "completed_by": list(
                PartResponse.objects.filter(
                    testpart=self, testresponse__assignment=assignment, completed=True
                ).values_list("testresponse__student", flat=True)
            ),
        }

        for practice, questions in (
            (True, self.questions.filter(is_practice=True)),
            (False, self.questions.filter(is_practice=False)),
        ):
            for question in questions.order_by("order"):
                question_data: dict[str, Any] = {
                    "id": question.id,
                    "question_type": question.question_type,
                    "possible_answers": [],
                    "instruction_sequence": (
                        question.instruction_sequence.to_json()
                        if hasattr(question, "instruction_sequence")
                        else None
                    ),
                    "reminder": question.reminder,
                    "reminder_interval": question.reminder_interval,
                    "reminderSource": None,
                    "timeout": question.timeout,
                    "continue_when_instruction_is_complete": (
                        question.continue_when_instruction_is_complete
                    ),
                    "play_sound_when_instruction_is_complete": (
                        question.play_sound_when_instruction_is_complete
                    ),
                    "confirm_correct_answer": question.confirm_correct_answer,
                    "advance_automatically": question.advance_automatically,
                    "is_questionnaire": question.is_questionnaire,
                    "allow_replaying_instruction_sequence": (
                        question.allow_replaying_instruction_sequence
                    ),
                    "writing_guidance": question.writing_guidance,
                    "result_group": question.result_group,
                }
                question_data["existing_answers"] = question.get_existing_answers(
                    assignment
                )

                if question.reminder_source:
                    question_data["reminderSource"] = question.reminder_source.url
                if question.hint_source:
                    question_data["hintSource"] = question.hint_source.url
                if question.challenge:
                    question_data.update(
                        {
                            "challenge_id": question.challenge.id,
                            "challenge_name": question.challenge.name,
                            "challenge_text": question.challenge.text,
                            "localized_challenge_text": (
                                question.challenge.localized_text
                            ),
                            "challenge_image_url": None,
                            "challenge_sound_url": None,
                        }
                    )
                    if question.challenge.sound:
                        question_data["challenge_sound_url"] = (
                            question.challenge.sound.url
                        )
                    if question.challenge.image:
                        question_data["challenge_image_url"] = (
                            question.challenge.image.url
                        )

                for answer in question.possible_answers.all():
                    answer_data = {
                        "id": answer.id,
                        "resource_id": answer.resource.id,
                        "resource_name": answer.resource.name,
                        "index": answer.index,
                        "resource_image_url": (
                            answer.resource.image.url if answer.resource.image else None
                        ),
                        "resource_sound_url": (
                            answer.resource.sound.url if answer.resource.sound else None
                        ),
                        "resource_text": answer.resource.text,
                        "localized_resource_text": answer.resource.localized_text,
                        "correctness": answer.correctness,
                        "locked": answer.locked,
                    }
                    question_data["possible_answers"].append(answer_data)

                key = "practice" if practice else "questions"
                part_data[key].append(question_data)

        return part_data

    @staticmethod
    def instruction_sequence_outro(sounds):
        done, options, understood, not_understood, choose = sounds
        return {
            "question_type": QuestionType.NO_INPUT_REQUIRED,
            "instruction_sequence": [
                {"action": "hide", "element": "next"},
                {"action": "hide", "element": "repeat", "delayAfter": 750},
                {"action": "playSound", "resource": done, "delayAfter": 1250},
                {"action": "show", "element": "next"},
                {"action": "show", "element": "repeat"},
                {"action": "fadeOut", "element": "next"},
                {"action": "fadeOut", "element": "repeat"},
                {"action": "setRepeatButtonDestination", "data": "1"},
                {"action": "fadeIn", "element": "repeat"},
                {"action": "fadeIn", "element": "next", "delayAfter": 1},
                {"action": "playSound", "resource": options, "delayAfter": 750},
                {"action": "highlight", "element": "next"},
                {"action": "playSound", "resource": understood, "delayAfter": 750},
                {"action": "highlight", "element": "repeat"},
                {"action": "playSound", "resource": not_understood, "delayAfter": 1250},
                {"action": "highlight", "element": "next"},
                {"action": "highlight", "element": "repeat"},
                {"action": "playSound", "resource": choose, "delayAfter": 750},
            ],
        }

    @staticmethod
    def dyslexia_instruction_sequence_outro(repeat_destination):
        sounds = "resources/L014-015 Gentag og Videre knap"
        return {
            "question_type": QuestionType.NO_INPUT_REQUIRED,
            "instruction_sequence": [
                {"action": "show", "element": "next"},
                {"action": "show", "element": "repeat"},
                {"action": "setRepeatButtonDestination", "data": repeat_destination},
                {"action": "playSound", "resource": f"{sounds}/L014.mp3"},
                {"action": "highlight", "element": "repeat", "delayAfter": 750},
                {"action": "playSound", "resource": f"{sounds}/L015.mp3"},
                {"action": "highlight", "element": "next", "delayAfter": 750},
            ],
        }

    def update_or_create_test_resources(self, questions_data, is_practice=False):
        lookups: list[tuple] = []

        def resource(**lookup):
            key = tuple(sorted(lookup.items()))
            lookups.append(key)
            return key

        def answer_resource(answer):
            mime_type, _ = mimetypes.guess_type(answer)
            if mime_type and mime_type.startswith("image"):
                return resource(name=os.path.basename(answer), image=answer)
            return resource(name=answer, text=answer)

        questions: list[tuple] = []
        for order, data in enumerate(questions_data):
            if data.get("question_type") == "instruction_sequence_outro":
                data = self.instruction_sequence_outro(data["sounds"])
            elif data.get("question_type") == "dyslexia_instruction_sequence_outro":
                data = self.dyslexia_instruction_sequence_outro(
                    data.get("repeat_destination", "0")
                )

            question = {"part_id": self.pk, "is_practice": is_practice, "order": order}

            if "image" in data or "sound" in data or "text" in data:
                challenge = {
                    "name": "challenge",
                    "image": data.get("image", ""),
                    "sound": data.get("sound", ""),
                    "text": data.get("text"),
                }
                if "text_da" in data:
                    challenge["text_da"] = data["text_da"]
                question["challenge_id"] = resource(**challenge)
            else:
                question["challenge_id"] = None

            question["question_type"] = data.get(
                "question_type", QuestionType.NO_INPUT_REQUIRED
            )
            question["reminder"] = data.get("reminder", self.reminder)
            question["reminder_interval"] = data.get(
                "reminder_interval", self.reminder_interval
            )
            question_reminder_source = data.get("reminder_source", self.reminder_source)
            if question_reminder_source is not None:
                question["reminder_source_id"] = resource(
                    name=str(question_reminder_source),
                    sound=str(question_reminder_source),
                )
            question_hint_source = data.get("hint_source")
            if question_hint_source is not None:
                question["hint_source_id"] = resource(
                    name=question_hint_source, sound=question_hint_source
                )
            if "timeout" in data and not is_practice:
                question["timeout"] = data["timeout"]
            else:
                question["timeout"] = 0
            question["continue_when_instruction_is_complete"] = data.get(
                "continue_when_instruction_is_complete", True
            )
            question["play_sound_when_instruction_is_complete"] = data.get(
                "play_sound_when_instruction_is_complete", True
            )
            question["confirm_correct_answer"] = data.get(
                "confirm_correct_answer", True
            )
            question["advance_automatically"] = data.get("advance_automatically", False)
            question["is_questionnaire"] = data.get("is_questionnaire", False)
            question["allow_replaying_instruction_sequence"] = data.get(
                "allow_replaying_instruction_sequence", False
            )
            question["writing_guidance"] = data.get("writing_guidance", False)
            question["result_group"] = data.get("result_group")

            instructions = None
            if "instruction_sequence" in data:
                instructions = [
                    {
                        "order": instruction_order,
                        "action": instruction["action"],
                        "element": instruction.get("element"),
                        "resource_id": (
                            None
                            if instruction.get("resource") is None
                            else resource(
                                name=instruction["resource"],
                                sound=instruction["resource"],
                            )
                        ),
                        "data": instruction.get("data"),
                        "delay_after": instruction.get("delayAfter", 0),
                    }
                    for instruction_order, instruction in enumerate(
                        data["instruction_sequence"]
                    )
                ]

            possible_answers = []
            correct_index = data.get("correct_index")
            if data.get("correct"):
                possible_answers.append(
                    (
                        answer_resource(data["correct"]),
                        {"correctness": Correctness.CORRECT, "index": correct_index},
                    )
                )

            for answer in data.get("partially_correct") or []:
                possible_answers.append(
                    (
                        resource(name=answer, text=answer),
                        {"correctness": Correctness.PARTIAL},
                    )
                )

            for index, answer in enumerate(data.get("wrong") or []):
                if correct_index is not None and index >= correct_index:
                    index += 1
                possible_answers.append(
                    (
                        answer_resource(answer),
                        {"correctness": Correctness.WRONG, "index": index},
                    )
                )

            # Options of a question without a wrong answer, e.g. in a questionnaire
            options = data.get("options", [])
            for index, (option, option_da) in enumerate(
                zip(options, data.get("options_da", [""] * len(options)))
            ):
                possible_answers.append(
                    (
                        resource(name=option, text=option, text_da=option_da),
                        {
                            "correctness": Correctness.CORRECT,
                            "index": index,
                            "locked": option in data.get("locked_options", []),
                        },
                    )
                )

            if data.get("set1") and data.get("set2"):
                for index, answer in enumerate(data["set1"] + data["set2"]):
                    if answer in data["set1"] and answer == data["correct"][0]:
                        correctness = Correctness.CORRECT
                    elif answer in data["set2"] and answer == data["correct"][1]:
                        correctness = Correctness.CORRECT
                    else:
                        correctness = Correctness.WRONG
                    set_name = "set1" if answer in data["set1"] else "set2"
                    possible_answers.append(
                        (
                            resource(text=answer, name=f"{answer}-{set_name}"),
                            {"correctness": correctness, "index": index},
                        )
                    )

            questions.append((question, instructions, possible_answers))

        resource_pks = TestResource.get_or_create_many(lookups)

        for question, instructions, possible_answers in questions:
            for field in ("challenge_id", "reminder_source_id", "hint_source_id"):
                question[field] = resource_pks.get(question.get(field))
            for instruction in instructions or []:
                instruction["resource_id"] = resource_pks.get(
                    instruction["resource_id"]
                )

        # Synchronize questions
        existing_questions = {
            question.order: question
            for question in self.questions.filter(is_practice=is_practice)
        }
        desired_questions = {
            question["order"]: question
            for question, instructions, possible_answers in questions
        }
        question_rows = sync_rows(TestQuestion, existing_questions, desired_questions)
        question_ids = {order: row.pk for order, row in question_rows.items()}

        # Synchronize instruction sequences
        existing_sequences = {
            sequence.question_id: sequence
            for sequence in InstructionSequence.objects.filter(
                question__in=question_ids.values()
            )
        }
        desired_sequences = {}
        for question, instructions, possible_answers in questions:
            if instructions is not None:
                question_id = question_ids[question["order"]]
                desired_sequences[question_id] = {"question_id": question_id}
        sequences = sync_rows(
            InstructionSequence, existing_sequences, desired_sequences
        )

        # Synchronize instructions
        existing_instructions = {
            (instruction.sequence_id, instruction.order): instruction
            for instruction in Instruction.objects.filter(
                sequence__in=sequences.values()
            )
        }
        desired_instructions = {}
        for question, instructions, possible_answers in questions:
            if instructions is None:
                continue
            question_id = question_ids[question["order"]]
            sequence_id = sequences[question_id].pk
            for instruction in instructions:
                key = (sequence_id, instruction["order"])
                desired_instructions[key] = {"sequence_id": sequence_id, **instruction}
        sync_rows(Instruction, existing_instructions, desired_instructions)

        # Synchronize possible answers
        existing_possible_answers = {
            (answer.question_id, answer.resource_id): answer
            for answer in PossibleAnswer.objects.filter(
                question__in=question_ids.values()
            )
        }
        desired_possible_answers = defaultdict(dict)
        for question, instructions, possible_answers in questions:
            question_id = question_ids[question["order"]]
            for lookup, values in possible_answers:
                resource_id = resource_pks[lookup]
                key = (question_id, resource_id)
                desired_possible_answers[key]["question_id"] = question_id
                desired_possible_answers[key]["resource_id"] = resource_id
                desired_possible_answers[key].update(values)
        sync_rows(PossibleAnswer, existing_possible_answers, desired_possible_answers)

    def set_data_breakdown_ranges(self, field_name, ranges: List[Tuple[int, int]]):
        if field_name not in (
            "answer_time_data_breakdown",
            "wordlength_data_breakdown",
            "wordcount_data_breakdown",
        ):
            raise ValueError(f"Incorrect field_name '{field_name}'")
        field = getattr(self, field_name)
        breakdowns = []
        for range in ranges:
            breakdown, _ = TestPartResultsBreakdownRange.objects.get_or_create(
                lower=range[0],
                upper=range[1],
            )
            breakdowns.append(breakdown)
        field.set(breakdowns)

    @cached_property
    def answer_time_data_breakdown_ranges(self):
        return [r.as_tuple for r in self.answer_time_data_breakdown.all()]

    @cached_property
    def answer_wordlength_data_ranges(self):
        return [r.as_tuple for r in self.wordlength_data_breakdown.all()]

    @cached_property
    def answer_wordcount_data_ranges(self):
        return [r.as_tuple for r in self.wordcount_data_breakdown.all()]


class TestQuestionQuerySet(QuerySet):

    def result_groups_names(self) -> List[str | None]:
        return list(
            self.filter(result_group__isnull=False)
            .distinct("result_group")
            .values_list("result_group", flat=True)
        ) or [None]

    def result_groups_q(self) -> Dict[str | None, Q]:
        keys = self.result_groups_names()
        return {key: Q(result_group=key) if key else Q() for key in keys}

    def result_groups_map(self) -> "Dict[str|None, TestQuestionQuerySet]":
        return {key: self.filter(q) for key, q in self.result_groups_q().items()}


class TestQuestion(models.Model):

    objects = TestQuestionQuerySet.as_manager()

    history = HistoricalRecords()

    part = models.ForeignKey(
        TestPart,
        on_delete=models.CASCADE,
        related_name="questions",
        null=False,
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        blank=False,
        null=False,
        db_index=True,
    )
    challenge = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
    )
    is_practice = models.BooleanField(
        blank=False,
        null=False,
        default=False,
    )
    question_type = models.CharField(
        choices=QuestionType,
        default=QuestionType.MULTIPLE_CHOICE,
    )
    timeout = models.PositiveIntegerField(
        blank=False,
        null=False,
        default=0,
        help_text="Time to answer question, in milliseconds",
    )
    reminder = models.PositiveIntegerField(
        blank=False,
        null=False,
        default=0,
        help_text="Time after which to play reminder sound, in milliseconds",
    )
    reminder_interval = models.PositiveIntegerField(
        blank=True,
        null=True,
        default=None,
        help_text=(
            "Time between repeats of the reminder sound, in milliseconds. "
            "Leave empty to only play the reminder once"
        ),
    )
    reminder_source = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="reminder_testquestion",
    )
    hint_source = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="hint_testquestion",
    )
    continue_when_instruction_is_complete = models.BooleanField(default=True)
    play_sound_when_instruction_is_complete = models.BooleanField(default=True)
    # Whether a correct answer to a practice question turns green and plays a sound
    confirm_correct_answer = models.BooleanField(default=True)
    advance_automatically = models.BooleanField(default=False)
    # The test leader answers a questionnaire, while the test person sees the question
    is_questionnaire = models.BooleanField(default=False)
    allow_replaying_instruction_sequence = models.BooleanField(default=False)
    writing_guidance = models.BooleanField(
        default=False,
        help_text="Show the correct answer of a free text question in grey",
    )
    result_group = models.CharField(
        blank=True,
        null=True,
    )

    @property
    def correct_answer(self) -> "PossibleAnswer|None":
        return self.possible_answers.filter(correctness=Correctness.CORRECT).first()

    def get_existing_answers(self, assignment):

        existing_answers = QuestionResponse.objects.filter(
            partresponse__testresponse__assignment=assignment,
            question=self,
        )

        existing = {}
        for answer in existing_answers:
            existing[answer.student.pk] = answer.to_json()
        return dict(existing)

    def __str__(self) -> str:
        return f"{str(self.part)} / {self.pk}"


class InstructionSequence(models.Model):
    history = HistoricalRecords()

    question = models.OneToOneField(
        TestQuestion,
        on_delete=models.CASCADE,
        related_name="instruction_sequence",
    )

    def to_json(self) -> dict:
        return {
            "instructions": [
                instr.to_json() for instr in self.instructions.order_by("order")
            ]
        }

    def __str__(self) -> str:
        return (
            f"{self.question.part.name}: sequence {self.pk} "
            f"(question {self.question_id})"
        )


class Instruction(models.Model):
    history = HistoricalRecords()

    sequence = models.ForeignKey(
        InstructionSequence,
        on_delete=models.CASCADE,
        related_name="instructions",
    )

    order = models.PositiveSmallIntegerField(
        default=0,
        blank=False,
        null=False,
        db_index=True,
    )

    action = models.CharField(
        max_length=32,
        choices=InstructionAction.choices,
    )

    element = models.CharField(
        max_length=64,
        blank=True,
        null=True,
        help_text="DOM element id or logical name",
    )

    resource = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        help_text="Used for playSound / show image",
    )

    data = models.CharField(
        max_length=255,
        null=True,
        blank=True,
    )

    delay_after = models.IntegerField(
        default=0,
        help_text="Delay in milliseconds after this instruction",
    )

    class Meta:
        ordering = ["order"]

        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        action=InstructionAction.PLAY_SOUND,
                        resource__isnull=False,
                    )
                    | ~models.Q(action=InstructionAction.PLAY_SOUND)
                ),
                name="play_sound_requires_resource",
            ),
        ]

    def to_json(self) -> dict:
        data = {
            "action": self.action,
            "delayAfter": self.delay_after,
        }

        if self.element:
            data["element"] = self.element

        if self.resource and self.resource.url:
            data["url"] = self.resource.url

        if self.data is not None:
            data["data"] = self.data

        return data

    def __str__(self) -> str:
        return f"{self.sequence} [{self.order}] {self.action}"


class PossibleAnswer(models.Model):
    class Meta:
        ordering = ["index"]

    history = HistoricalRecords()

    question = models.ForeignKey(
        TestQuestion,
        on_delete=models.CASCADE,
        related_name="possible_answers",
    )
    resource = models.ForeignKey(
        TestResource,
        on_delete=models.PROTECT,
        blank=False,
        null=False,
    )

    correctness = models.CharField(
        max_length=8,
        choices=Correctness.choices,
        default=Correctness.WRONG,
        blank=False,
        null=False,
    )

    index = models.IntegerField(
        default=None,
        null=True,
        blank=True,
        help_text="index where this answer should be shown in mutiple-choice questions",
    )

    locked = models.BooleanField(
        default=False,
        help_text="A locked answer is shown, but cannot be chosen",
    )

    def __str__(self) -> str:
        return f"{self.question} / {self.get_correctness_display()}"

    @property
    def is_teacher_judged(self):
        return self.resource.text in ("true", "false")


class TestResponseQuerySet(PermissionsQuerySet):

    @property
    def model_name(self):
        return "Class"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(student__institution__in=institutions)
        if user.is_teacher or user.is_test_leader:
            return self.filter(
                assignment__in=TestAssignment.objects.filter_user_object_permissions(
                    user, action
                )
            )
        return self.none()

    def annotate_correct_count(
        self, output_key: str, filter: Q | None = None
    ) -> "TestResponseQuerySet":
        if filter is None:
            filter = Q()
        relation = "partresponses__questionresponses"
        filter &= Q(**{f"{relation}__question__is_practice": False})

        def count_with(correctness: Correctness) -> Count:
            return Count(
                relation, filter=filter & Q(**{f"{relation}__correctness": correctness})
            )

        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    count_with(Correctness.CORRECT)
                    + count_with(Correctness.PARTIAL)
                    * Value(PARTIAL_SCORE, output_field=FloatField()),
                    output_field=FloatField(),
                )
            }
        )

    def annotate_ordering(
        self, order_key: str, output_key: str, ascending: bool
    ) -> "TestResponseQuerySet":
        ordering = F(order_key)
        return self.annotate(
            **{
                output_key: Window(
                    expression=RowNumber(),
                    order_by=ordering.asc() if ascending else ordering.desc(),
                )
            }
        )

    def annotate_proportion(
        self, count_key: str, output_key: str, questions_count: int
    ) -> "TestResponseQuerySet":
        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    F(count_key)
                    / NullIf(Value(questions_count, output_field=FloatField()), 0.0),
                    output_field=FloatField(),
                )
            }
        )

    def annotate_score_category(
        self, proportion_key: str, output_key: str
    ) -> "TestResponseQuerySet":

        default_key = CorrectnessCategory.default().pk
        cases = []

        # We only need to find a CorrectnessCategory if the student has
        # answered at least one question
        #
        # Students who have not answered a single question are marked with the default
        # correctness category ("Ikke fuldført")
        completed_filter = Q(completed=True) & Exists(
            QuestionResponse.objects.filter(
                partresponse__testresponse=OuterRef("pk"),
                question__is_practice=False,
            )
        )

        for category in CorrectnessCategory.non_default():
            if category.lower_proportion_limit == 0.0:
                lower_filter = Q(
                    **{f"{proportion_key}__gte": category.lower_proportion_limit}
                )
            else:
                lower_filter = Q(
                    **{f"{proportion_key}__gt": category.lower_proportion_limit}
                )
            upper_filter = Q(
                **{f"{proportion_key}__lte": category.upper_proportion_limit}
            )
            cases.append(
                When(
                    completed_filter & lower_filter & upper_filter,
                    then=Value(category.pk),
                )
            )

        return self.annotate(**{output_key: Case(*cases, default=Value(default_key))})


class TestResponse(PermissionsMixin, models.Model):

    objects = TestResponseQuerySet.as_manager()

    history = HistoricalRecords()

    def clean(self):
        if self.assignment.student is not None:
            if self.student != self.assignment.student:
                raise ValidationError({"student": _("Student must match assignment.")})
        else:
            if self.assignment.klasse not in self.student.classes.all():
                class_pks = [c.pk for c in self.student.classes.all()]
                raise ValidationError(
                    {
                        "student": _(
                            f"Student classes (pk={class_pks}) must match"
                            + f" assignment class (pk={self.assignment.klasse.pk})."
                        )
                    }
                )

    assignment = models.ForeignKey(
        TestAssignment,
        on_delete=models.CASCADE,
        related_name="responses",
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name="responses",
        blank=False,
        null=False,
    )
    completed = models.BooleanField(
        blank=False,
        null=False,
        default=False,
    )
    cancelled = models.BooleanField(
        blank=False,
        null=False,
        default=False,
    )
    flagged = models.BooleanField(
        blank=True,
        null=False,
        default=False,
    )

    def __str__(self) -> str:
        return f"{str(self.assignment)} / {str(self.student)}"


class PartResponseQuerySet(PermissionsQuerySet):

    @property
    def model_name(self):
        return "PartResponse"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(testresponse__student__institution__in=institutions)
        if user.is_teacher or user.is_test_leader:
            return self.filter(
                testresponse__assignment__in=(
                    TestAssignment.objects.filter_user_object_permissions(user, action)
                )
            )
        return self.none()

    def annotate_questionresponses_count(
        self, output_key: str, filter: Q | None = None
    ) -> "PartResponseQuerySet":
        if filter is None:
            filter = Q()
        return self.annotate(
            **{
                output_key: Coalesce(
                    Subquery(
                        QuestionResponse.objects.filter(
                            partresponse=OuterRef("pk"),
                        )
                        .filter(filter)
                        .values("partresponse")
                        .annotate(count=Count("id"))
                        .values("count")
                    ),
                    0,
                )
            }
        )

    def annotate_score(self, output_key: str, filter: Q) -> "PartResponseQuerySet":
        return self.annotate(
            **{
                output_key: Coalesce(
                    Subquery(
                        QuestionResponse.objects.filter(
                            partresponse=OuterRef("pk"),
                        )
                        .filter(filter)
                        .values("partresponse")
                        .annotate(
                            score=ExpressionWrapper(
                                Count("id", filter=Q(correctness=Correctness.CORRECT))
                                + Count("id", filter=Q(correctness=Correctness.PARTIAL))
                                * Value(PARTIAL_SCORE, output_field=FloatField()),
                                output_field=FloatField(),
                            )
                        )
                        .values("score")
                    ),
                    0.0,
                    output_field=FloatField(),
                )
            }
        )

    def annotate_questions_count(
        self, output_key: str, filter: Q | None = None
    ) -> "PartResponseQuerySet":
        if filter is None:
            filter = Q()
        return self.annotate(
            **{
                output_key: Coalesce(
                    Subquery(
                        TestQuestion.objects.filter(
                            part=OuterRef("testpart"),
                        )
                        .filter(filter)
                        .values("part")
                        .annotate(count=Count("id"))
                        .values("count")
                    ),
                    0,
                )
            }
        )

    def annotate_ordering(
        self, order_key: str, output_key: str, ascending: bool
    ) -> "PartResponseQuerySet":
        ordering = F(order_key)
        return self.annotate(
            **{
                output_key: Window(
                    expression=RowNumber(),
                    order_by=ordering.asc() if ascending else ordering.desc(),
                )
            }
        )

    def annotate_proportion(
        self, total_key: str, count_key: str, output_key: str
    ) -> "PartResponseQuerySet":
        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    Cast(count_key, output_field=FloatField())
                    / NullIf(F(total_key), 0),
                    output_field=FloatField(),
                )
            }
        )

    def annotate_percentage(self, proportion_key: str, output_key: str):
        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    F(proportion_key) * Value(100), output_field=IntegerField()
                )
            }
        )

    def annotate_score_category(
        self, proportion_key: str, output_key: str
    ) -> "PartResponseQuerySet":

        default_key = CorrectnessCategory.default().pk
        cases = []
        completed_filter = Q(completed=True)

        for category in CorrectnessCategory.non_default():
            if category.lower_proportion_limit == 0.0:
                lower_filter = Q(
                    **{f"{proportion_key}__gte": category.lower_proportion_limit}
                )
            else:
                lower_filter = Q(
                    **{f"{proportion_key}__gt": category.lower_proportion_limit}
                )
            upper_filter = Q(
                **{f"{proportion_key}__lte": category.upper_proportion_limit}
            )
            cases.append(
                When(
                    completed_filter & lower_filter & upper_filter,
                    then=Value(category.pk),
                )
            )

        return self.annotate(**{output_key: Case(*cases, default=Value(default_key))})

    def annotate_question_sum_answer_time(self, output_key, filter: Q | None = None):
        # output_key will be annotated with the sum of answer time in milliseconds
        if filter is None:
            filter = Q()
        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    Subquery(
                        QuestionResponse.objects.filter(
                            partresponse=OuterRef("pk"),
                        )
                        .filter(filter)
                        .values("partresponse")
                        .annotate(total_finished_after=Sum("finished_after"))
                        .values("total_finished_after")
                    ),
                    output_field=IntegerField(),
                )
            }
        )

    def annotate_question_average_answers_per_minute(
        self, count_key, time_key, output_key
    ):
        return self.annotate(
            **{
                output_key: ExpressionWrapper(
                    (Cast(count_key, output_field=FloatField()) / F(time_key))
                    * Value(60000),  # Convert milliseconds to minutes
                    output_field=FloatField(),
                )
            }
        )


class PartResponse(PermissionsMixin, models.Model):

    objects = PartResponseQuerySet.as_manager()

    history = HistoricalRecords()

    testresponse = models.ForeignKey(
        TestResponse,
        on_delete=models.CASCADE,
        related_name="partresponses",
    )
    testpart = models.ForeignKey(
        TestPart,
        on_delete=models.CASCADE,
        related_name="partresponses",
    )
    started_at = models.DateTimeField(
        null=True,
    )
    finished_after = models.IntegerField(
        verbose_name=_("Gennemførselstid i millisekunder"),
        blank=True,
        null=True,
    )
    completed = models.BooleanField(
        blank=False,
        null=False,
        default=False,
    )

    def __str__(self) -> str:
        return f"{str(self.testresponse)} / {str(self.finished_after)}"

    @property
    def correctness_category_answered(self):
        responses = self.questionresponses.filter(question__is_practice=False)
        score = (
            responses.filter(correctness=Correctness.CORRECT).count()
            + responses.filter(correctness=Correctness.PARTIAL).count() * PARTIAL_SCORE
        )
        responses_count = responses.count()
        if responses_count == 0:
            # E.g. a part which was skipped during its practice questions
            return CorrectnessCategory.default()
        correct_proportion_of_answered = score / float(responses_count)
        return CorrectnessCategory.categorize_proportion(correct_proportion_of_answered)


class QuestionResponseQuerySet(PermissionsQuerySet):

    @property
    def model_name(self):
        return "QuestionResponse"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_reading_supervisor:
            institutions = user.institutions.all()  # type: ignore[attr-defined]
            return self.filter(
                partresponse__testresponse__student__institution__in=institutions
            )
        if user.is_teacher or user.is_test_leader:
            return self.filter(
                partresponse__testresponse__assignment__in=(
                    TestAssignment.objects.filter_user_object_permissions(user, action)
                )
            )
        return self.none()


class QuestionResponse(PermissionsMixin, models.Model):

    objects = QuestionResponseQuerySet.as_manager()

    history = HistoricalRecords()

    question = models.ForeignKey(
        TestQuestion,
        on_delete=models.CASCADE,
        related_name="questionresponse",
    )
    partresponse = models.ForeignKey(
        PartResponse,
        on_delete=models.CASCADE,
        related_name="questionresponses",
    )
    answer_option = models.ForeignKey(
        PossibleAnswer,
        verbose_name=_("Svar valgt af testdeltageren"),
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    answer_text = models.TextField(
        verbose_name=_("Svar indtastet af testdeltageren"),
        blank=True,
        null=True,
    )
    answer_sound = models.FileField(
        verbose_name=_("Svar indtalt af testdeltageren"),
        upload_to="answers",
        blank=True,
        null=True,
    )
    correctness = models.CharField(
        max_length=8, choices=Correctness.choices, null=True, blank=True
    )
    submitted_at = models.DateTimeField(
        auto_now_add=True,
    )
    finished_after = models.IntegerField(
        verbose_name=_("Completion time in milliseconds"), blank=True, null=True
    )
    note = models.TextField(
        null=True,
        blank=True,
    )
    actual_pronunciation = models.TextField(
        null=True,
        blank=True,
    )

    def __str__(self) -> str:
        return f"{str(self.question)} / {str(self.partresponse)}"

    def to_json(self):
        return {"correctness": self.correctness}

    @property
    def student(self):
        return self.partresponse.testresponse.student


class HandledEvent(TextChoices):
    QUESTION_DISPLAYED = "question.displayed"
    QUESTION_ANSWERED = "question.answered"
    QUESTION_FEEDBACK = "question.feedback"
    PART_COMPLETE = "part.complete"
    TEST_COMPLETE = "test.complete"
    TEST_CANCELLED = "test.cancelled"


class Message(models.Model):
    uuid = models.UUIDField(
        primary_key=True,
    )
    received = models.DateTimeField(auto_now_add=True)
    processed = models.DateTimeField(blank=True, null=True)
    event = models.CharField(max_length=32, choices=HandledEvent.choices)
    data = models.JSONField()
    error = models.TextField(blank=True, null=True)
    user = models.ForeignKey(
        User,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )

    @cached_property
    def student(self):
        # Obtain student from assignment
        assignment = self.assignment
        if assignment.student is not None:
            return assignment.student

        # Obtain student id from sending user (should work for group tests)
        try:
            return Student.objects.get(user_ptr=self.user)
        except Student.DoesNotExist:
            pass

        # The only way we get here is if the sender is a Teacher
        # (or other non-Student), and it is not an individual test room
        return None

    @cached_property
    def assignment(self):
        assignment_id = self.data.get("assignmentId")
        if assignment_id is None:
            raise MissingIdException(f"No assignmentId in message {self.uuid}")
        return TestAssignment.objects.get(pk=assignment_id)

    @cached_property
    def question(self):
        question_id = self.data.get("questionId")
        if question_id is None:
            raise MissingIdException(f"No questionId in message {self.uuid}")
        return TestQuestion.objects.get(pk=question_id, part=self.part.id)

    @cached_property
    def part(self):
        part_id = self.data.get("partId")
        if part_id is None:
            raise MissingIdException(f"No partId in message {self.uuid}")
        return TestPart.objects.get(pk=part_id)

    @cached_property
    def test_response(self):
        test_response, created = TestResponse.objects.get_or_create(
            assignment=self.assignment,
            student=self.student,
        )
        return test_response

    @cached_property
    def part_response(self):
        part_response, created = PartResponse.objects.get_or_create(
            testresponse=self.test_response,
            testpart=self.part,
        )
        return part_response

    @cached_property
    def question_response(self):
        try:
            return QuestionResponse.objects.get(
                question=self.question,
                partresponse=self.part_response,
            )
        except QuestionResponse.DoesNotExist:
            return QuestionResponse(
                question=self.question,
                partresponse=self.part_response,
            )

    def handle(self):  # pragma: no cover
        if self.processed is not None:
            return

        # Message is new, process it so that significant data is stored in other models
        try:
            # Answer times are measured from the first real question of a part
            if self.event == HandledEvent.QUESTION_DISPLAYED and not self.data.get(
                "practice"
            ):
                part = self.part_response
                if part.started_at is None:
                    part.started_at = timezone.now()
                    part.save(update_fields=["started_at"])

            elif self.event == HandledEvent.QUESTION_ANSWERED:
                choiceId = self.data.get("choiceId")
                duration = self.data.get("duration")
                choice: PossibleAnswer | None = (
                    self.question.possible_answers.get(pk=choiceId)
                    if choiceId is not None
                    else None
                )
                question_response = self.question_response

                # The test leader answers a questionnaire, see QUESTION_FEEDBACK
                if not self.question.is_questionnaire:
                    question_response.answer_option = choice
                question_response.answer_text = self.data.get("textAnswer")
                if "correctness" in self.data:
                    question_response.correctness = self.data["correctness"]

                question_response.finished_after = duration

                sound_data = self.data.get("recordingBase64")
                if sound_data is not None:
                    parts = sound_data.split(";")
                    metadata = {}
                    for part in parts[:-1]:
                        key, value = re.split(r":|=", part, maxsplit=1)
                        key = key.strip()
                        value = value.strip('" ')
                        if key == "codecs":
                            value = [s.strip() for s in value.split(",")]
                        metadata[key] = value
                    filetype = metadata["data"].split("/")[-1]
                    format, data = parts[-1].split(",", maxsplit=1)
                    if format == "base64":
                        question_response.answer_sound.save(
                            f"answer.{filetype}",
                            # TODO: convert bytes to the correct audio format
                            ContentFile(b64decode(data)),
                        )
                    else:
                        raise Exception(f"Invalid sound metadata: {metadata}")

                try:
                    question_response.full_clean()
                except ValidationError as e:
                    self.error = str(e)
                    raise e
                question_response.save()

            elif self.event == HandledEvent.QUESTION_FEEDBACK:
                question_response = self.question_response
                question_response.correctness = self.data.get("correctness")
                # An answer changed afterwards in the results table has no note
                if "note" in self.data:
                    question_response.note = self.data["note"]
                if "choiceId" in self.data:
                    question_response.answer_option = (
                        self.question.possible_answers.get(pk=self.data["choiceId"])
                    )
                question_response.actual_pronunciation = self.data.get(
                    "actualPronunciation"
                )
                question_response.save()

            elif self.event == HandledEvent.PART_COMPLETE:
                part = self.part_response
                part.completed = True
                part.finished_after = self.data.get("duration")
                part.save()

            elif self.event == HandledEvent.TEST_COMPLETE:
                test_response = self.test_response
                test_response.completed = True
                test_response.save()

            elif self.event == HandledEvent.TEST_CANCELLED:
                self.assignment.end()

        except Exception as e:
            self.processed = timezone.now()
            self.error = str(e)
            logger.error(e)
        finally:
            self.processed = timezone.now()
            self.save()


class CategoryColorChoice(TextChoices):
    GRAY = "gray"
    RED = "red"
    YELLOW = "yellow"
    GREEN = "green"
    BLUE = "blue"


class Category(models.Model):
    class Meta:
        abstract = True
        ordering = ["upper_proportion_limit"]

    upper_proportion_limit = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0.0)],
        null=True,
    )
    color_key = models.CharField(
        choices=CategoryColorChoice.choices,
        max_length=6,
        editable=False,
        null=False,
        unique=True,
    )
    label_da = models.CharField(max_length=30, null=False, blank=False)

    @property
    def label(self) -> str:
        return gettext(self.label_da)

    @classmethod
    def with_proportion(cls):
        return cls.objects.filter(upper_proportion_limit__isnull=False)

    @property
    def lower_proportion_limit(self) -> float | None:
        lower = (
            self.with_proportion()
            .filter(upper_proportion_limit__lt=self.upper_proportion_limit)
            .order_by("-upper_proportion_limit")
            .first()
        )
        if lower is None:
            return 0.0
        return lower.upper_proportion_limit

    @property
    def width(self) -> float | None:
        upper = self.upper_proportion_limit
        lower = self.lower_proportion_limit
        if upper is None or lower is None:
            return None
        return upper - lower

    @property
    def width_pct(self) -> float | None:
        width = self.width
        return 100.0 * width if width is not None else None

    @classmethod
    def categorize_proportion(cls, proportion: float) -> Self:
        if proportion < 0 or proportion > 1:
            raise ValueError("proportion must be between 0 and 1")
        qs = cls.with_proportion()
        return (
            qs.filter(upper_proportion_limit__gte=proportion)
            .order_by("upper_proportion_limit")
            .first()
        )

    @classmethod
    def validate_categories(cls):
        qs = cls.with_proportion()
        upper = qs.order_by("-id").first()
        if upper.upper_proportion_limit != 1:
            raise ValidationError(
                f"Topmost {cls.__name__} must have upper_proportion_limit 1"
            )

    @classmethod
    def pk_map(cls, reverse: bool = False):
        qs = cls.with_proportion()
        if reverse:
            qs = qs.order_by("-upper_proportion_limit")
        return {category.pk: category for category in qs}


class CorrectnessCategory(Category):
    is_default = models.BooleanField()
    history = HistoricalRecords()
    upper_proportion_limit = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        null=True,
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(upper_proportion_limit__isnull=False)
                | models.Q(color_key=CategoryColorChoice.GRAY),
                name="Only color_key: GRAY may have null upper limit",
            )
        ]
        verbose_name_plural = "CorrectnessCategories"

    @property
    def lower_proportion_limit(self) -> float | None:
        if self.is_default:
            return None
        return super().lower_proportion_limit

    @classmethod
    def categorize_proportion(cls, proportion: float | None) -> Self:
        if proportion is None:
            return CorrectnessCategory.default()
        else:
            return super().categorize_proportion(proportion)

    @classmethod
    def validate_categories(cls):
        if CorrectnessCategory.objects.filter(is_default=True).count() > 1:
            raise ValidationError(
                "More than one CorrectnessCategory with is_default=True"
            )
        if not CorrectnessCategory.objects.filter(is_default=True).exists():
            raise ValidationError("No CorrectnessCategory with is_default=True")
        super().validate_categories()

    @classmethod
    def default(cls):
        return CorrectnessCategory.objects.get(is_default=True)

    @classmethod
    def non_default(cls):
        return CorrectnessCategory.objects.filter(is_default=False)

    @staticmethod
    def partition_question_count(
        question_count: int,
    ) -> List["CategoryRange"]:
        if question_count <= 0:
            raise ValueError()
        lower: int | None = None
        partitions: List[CategoryRange] = []
        for category in CorrectnessCategory.non_default().order_by(
            "upper_proportion_limit"
        ):
            upper: int = floor(question_count * category.upper_proportion_limit)
            partitions.append(
                CategoryRange(
                    category=category,
                    lower_bound=0 if lower is None else lower + 1,
                    upper_bound=upper,
                )
            )
            lower = upper
        return partitions


@dataclass
class CategoryRange:
    category: Category
    lower_bound: int
    upper_bound: int


class ReadingSpeedCategory(Category):
    history = HistoricalRecords()

    class Meta:
        verbose_name_plural = "ReadingSpeedCategories"

    @classmethod
    def validate_categories(cls):
        pass

    def scaled(self, scale):
        return Proxy(
            self,
            scaled_width=partial(lambda scale: scale * self.width, scale),
        )

    @classmethod
    def pk_map(cls, reverse: bool = False, scale_max: float | None = None):
        if scale_max is None:
            return super().pk_map(reverse)
        qs = cls.with_proportion()
        if reverse:
            qs = qs.order_by("-upper_proportion_limit")
        items = list(qs)
        scale_max = max(scale_max, *[x.upper_proportion_limit for x in items])
        pk_map = {}
        first = True
        lower_scale = 1.0 / scale_max
        lower_size = sum([x.width for x in items[1:]])
        upper_scale = (1.0 - lower_scale * lower_size) / items[0].width

        for category in qs:  # pragma: no branch
            pk_map[category.pk] = category.scaled(upper_scale if first else lower_scale)
            first = False
        return pk_map


class EboksMessage(PermissionsMixin, models.Model):
    created = models.DateTimeField(
        auto_now_add=True,
    )
    sent = models.DateTimeField(
        null=True,
    )
    cpr_cvr = models.CharField(
        validators=[RegexValidator(r"\d{8,10}")],
    )
    title = models.CharField(
        max_length=255,
    )
    content_type = models.IntegerField()
    message_id = models.CharField(
        max_length=255,
    )
    status = models.CharField(
        choices=(
            ("created", _("Genereret")),
            # sent means that the message was successfully delivered to e-boks.
            ("sent", _("Afsendt")),
            # Successfully sent to proxy but awaiting post-processing
            ("post_processing", _("Afventer efterbehandling")),
            # Could not deliver message.
            ("failed", _("Afsendelse fejlet")),
        ),
        max_length=20,
    )
    recipient_status = models.CharField(
        choices=(
            ("", _("Gyldig e-Boks modtager")),
            ("exempt", _("Fritaget modtager")),
            ("invalid", _("Ugyldig E-boks modtager (sendes til efterbehandling)")),
            ("dead", _("Afdød")),
            ("minor", _("Mindreårig")),
        ),
        max_length=8,
    )
    post_processing_status = models.CharField(
        choices=(
            ("", ""),
            ("pending", _("Afventer processering")),
            ("address resolved", _("Fundet gyldig postadresse")),
            ("address not found", _("Ingen gyldig postadresse")),
            ("remote printed", _("Overført til fjernprint")),
        ),
        default="",
        blank=True,
        max_length=20,
    )
    is_postprocessing = models.BooleanField(
        default=False,
        db_index=True,
    )
    contents = models.FileField(
        null=True, upload_to=settings.LOCAL_EBOKS_PDF_STORAGE  # type: ignore
    )

    @classmethod
    def dispatch(
        cls,
        cpr_cvr: str,
        title: str,
        content_type: int,
        pdf_data: bytes,
        client: EboksClient | None = None,
    ) -> Self:
        message = cls(cpr_cvr=cpr_cvr, title=title, content_type=content_type)
        message.set_pdf_data(pdf_data)
        message.send(client=client)
        return message

    def set_pdf_data(self, pdf_data: bytes):
        name = f"{uuid.uuid4()}.pdf"
        self.contents.save(
            content=File(BytesIO(pdf_data), name=name), name=name, save=False
        )

    @cached_property
    def xml(self):
        pdf_data = self.contents.read()
        return self.generate_xml(self.cpr_cvr, self.title, self.content_type, pdf_data)

    def send(self, client: EboksClient | None = None) -> None:
        self.sent = timezone.now()
        created_client = False
        if not self.pk:
            self.save()
        if client is None:
            client = EboksClient.from_settings()
            created_client = True
        try:
            message_id = client.get_message_id()
            self.message_id = message_id
            response = client.send_message(self, message_id, 5)
            response_json = response.json()
        except MessageFailureException as e:
            self.status = "failed"
            self.message_id = e.message_id
            self.save(update_fields=["status", "message_id", "sent"])
            raise
        else:
            # message_id might have changed so get it from the response
            self.message_id = response_json["message_id"]
            # we always only have 1 recipient
            recipient = response_json["recipients"][0]
            self.recipient_status = recipient["status"]
            self.sent = timezone.now()
            if recipient["post_processing_status"] == "":
                self.status = "sent"
                self.is_postprocessing = False
            else:
                self.status = "post_processing"
                self.is_postprocessing = True
            self.save(
                update_fields=[
                    "status",
                    "message_id",
                    "sent",
                    "is_postprocessing",
                    "recipient_status",
                ]
            )
        finally:
            if created_client:
                client.close()

    @staticmethod
    def generate_xml(
        cpr_cvr: str, title: str, content_type_id: int, pdf_data: bytes
    ) -> bytes:
        if not cpr_cvr.isdigit():
            raise ValueError("cpr/cvr must be all digits")
        root = etree.Element("Dispatch", xmlns="urn:eboks:en:3.0.0")
        recipient = etree.Element("DispatchRecipient")
        recipient_id = etree.Element("Id")
        recipient_id.text = cpr_cvr
        recipient.append(recipient_id)
        r_type = etree.Element("Type")
        if len(cpr_cvr) == 10:
            r_type.text = "P"
        elif len(cpr_cvr) == 8:
            r_type.text = "V"
        else:
            raise ValueError(f"unknown recipient type for: {cpr_cvr}")
        recipient.append(r_type)
        nationality = etree.Element("Nationality")
        nationality.text = "DK"
        recipient.append(nationality)
        root.append(recipient)

        content_type = etree.Element("ContentTypeId")
        content_type.text = str(content_type_id)
        root.append(content_type)

        title_elemt = etree.Element("Title")
        title_elemt.text = title
        root.append(title_elemt)

        content = etree.Element("Content")
        data = etree.Element("Data")
        data.text = base64.b64encode(pdf_data).decode("utf-8")
        content.append(data)
        file_extension = etree.Element("FileExtension")
        file_extension.text = "pdf"
        content.append(file_extension)
        root.append(content)
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8")

    @staticmethod
    def update_final_statuses(client: EboksClient | None = None):
        if EboksMessage.objects.filter(is_postprocessing=True).exists():
            if client is None:
                client = EboksClient.from_settings()
            qs = EboksMessage.objects.filter(is_postprocessing=True)
            messages = {message.message_id: message for message in qs}
            response = client.get_recipient_status(list(messages.keys()))
            for response_message in response.json():
                message_id = response_message["message_id"]
                message = messages[message_id]
                recipient = response_message["recipients"][0]
                if recipient["post_processing_status"] != "pending":
                    message.status = "sent"
                    message.post_processing_status = recipient["post_processing_status"]
                    message.is_postprocessing = False
                    message.save(
                        update_fields=[
                            "status",
                            "post_processing_status",
                            "is_postprocessing",
                        ]
                    )


class ConsentRequestQuerySet(PermissionsQuerySet):
    @property
    def model_name(self):
        return "ConsentRequest"

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_parent_or_guardian:
            return self.filter(recipients=user)
        return self.none()  # pragma: no cover


def get_consent_request_id():
    return int_to_base36(randint(0, sys.maxsize))


class ConsentRequest(PermissionsMixin, models.Model):
    objects = ConsentRequestQuerySet.as_manager()  # type: ignore

    id = models.CharField(
        primary_key=True,
        max_length=32,
        default=get_consent_request_id,
        db_index=True,
        editable=False,
    )

    assignment = models.OneToOneField(
        TestAssignment,
        null=True,  # TODO: make this non-nullable
        on_delete=models.CASCADE,
    )

    requested_by = models.ForeignKey(
        TestLeader,
        on_delete=models.CASCADE,
        related_name="consent_requests",
    )

    test_person = models.ForeignKey(
        TestPerson,
        on_delete=models.CASCADE,
        related_name="consents",
    )

    recipients = models.ManyToManyField(
        ParentOrGuardian,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    message_sent_at = models.DateTimeField(
        null=True,
        blank=True,
    )


class ConsentResponseQuerySet(PermissionsQuerySet):
    @property
    def model_name(self):
        return "ConsentResponse"  # pragma: no cover

    def filter_user_object_permissions(self, user: User, action: str):
        if user.is_parent_or_guardian:
            return self.filter(request__recipients=user)
        return self.none()  # pragma: no cover


class ConsentResponse(PermissionsMixin, models.Model):
    objects = ConsentResponseQuerySet.as_manager()  # type: ignore

    request = models.OneToOneField(
        ConsentRequest,
        on_delete=models.CASCADE,
        related_name="response",
    )

    accepted = models.BooleanField(
        default=False,
    )

    given_by = models.ForeignKey(
        ParentOrGuardian,
        on_delete=models.CASCADE,
    )

    given_at = models.DateTimeField(
        auto_now_add=True,
    )
