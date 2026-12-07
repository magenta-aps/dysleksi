# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
import json
import logging

from django import forms
from django.db.models import Prefetch
from django.forms import (
    CharField,
    ModelChoiceField,
    ModelMultipleChoiceField,
    ValidationError,
    widgets,
)
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django_select2.forms import HeavySelect2Widget
from dynamic_forms import DynamicField, DynamicFormMixin

from dysleksi.mixins import CPRLookupMixin
from dysleksi.models import (
    GRADES,
    Class,
    ConsentRequest,
    ConsentResponse,
    Gender,
    Institution,
    ParentOrGuardian,
    PlannedDateTime,
    Student,
    Test,
    TestAssignment,
    TestPart,
    TestPerson,
    TestType,
    User,
)

logger = logging.getLogger(__name__)


class HTML5DateWidget(widgets.Input):
    input_type = "datetime-local"
    template_name = "django/forms/widgets/datetime.html"


class TestSelect(forms.Select):
    """`Select` widget which adds the names of the test parts of each test to a
    `data-parts` attribute on the corresponding `<option>` element. This allows the
    teacher UI to show which test parts a given test consists of.
    """

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if value:
            option["attrs"]["data-parts"] = json.dumps(
                [part.name for part in value.instance.parts.all()]
            )
        return option


def tests_of_type(test_type: TestType):
    return Test.objects.filter(test_type=test_type, custom=False).prefetch_related(
        Prefetch("parts", queryset=TestPart.objects.order_by("id"))
    )


class StartRoomForm(DynamicFormMixin, forms.ModelForm):
    class Meta:
        model = TestAssignment
        exclude = ("teacher", "test", "student", "student_subset")

    on_behalf_of_teacher = forms.ChoiceField(
        initial="n",
        required=False,
        choices=[("n", _("Nej")), ("y", _("Ja"))],
        label=_("Planlæg på vegne af lærer"),
        widget=forms.RadioSelect(),
    )

    name = forms.CharField(
        initial=_("Ny test"),
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "inline-field",
                "placeholder": _("Ny test"),
            }
        ),
    )

    test_type = forms.ChoiceField(
        initial="group",
        required=True,
        choices=[
            (TestType.GROUP, _("Gruppetest")),
            (TestType.INDIVIDUAL, _("Individuel test")),
        ],
        label=_("Vælg testtype"),
        widget=forms.RadioSelect(),
    )

    klasse = DynamicField(
        ModelChoiceField,
        required=False,
        queryset=lambda form: form.teacher.accessible_classes,
        widget=forms.HiddenInput(),
    )

    students = DynamicField(
        ModelMultipleChoiceField,
        required=False,
        queryset=lambda form: Student.objects.filter(
            classes__in=form.teacher.accessible_classes
        ).distinct(),
        label=_("Vælg testdeltagere"),
    )

    is_test_part = forms.ChoiceField(
        initial="test",
        required=True,
        choices=[("test", _("Testpakke")), ("part", _("Deltest"))],
        label=_("Vælg testsammensætning"),
        widget=forms.RadioSelect(),
    )

    class_test = DynamicField(
        ModelChoiceField,
        required=lambda form: (
            form.data.get("test_type") == TestType.GROUP
            and form.data.get("is_test_part") == "test"
            and form.data.get("klasse") is not None
        ),
        queryset=tests_of_type(TestType.GROUP),
        label=_("Vælg testpakke"),
        widget=TestSelect(),
    )

    class_test_parts = DynamicField(
        ModelMultipleChoiceField,
        required=lambda form: (
            form.data.get("test_type") == TestType.GROUP
            and form.data.get("is_test_part") == "part"
            and form.data.get("klasse") is not None
        ),
        queryset=TestPart.objects.filter(tests__test_type=TestType.GROUP).distinct(),
        label=_("Vælg deltests"),
        widget=forms.CheckboxSelectMultiple(),
    )

    student_test = DynamicField(
        ModelChoiceField,
        required=lambda form: (
            form.data.get("test_type") == TestType.INDIVIDUAL
            and form.data.get("is_test_part") == "test"
            and form.data.get("students") is not None
        ),
        queryset=tests_of_type(TestType.INDIVIDUAL),
        label=_("Vælg testpakke"),
        widget=TestSelect(),
    )

    student_test_parts = DynamicField(
        ModelMultipleChoiceField,
        required=lambda form: (
            form.data.get("test_type") == TestType.INDIVIDUAL
            and form.data.get("is_test_part") == "part"
            and form.data.get("students") is not None
        ),
        queryset=TestPart.objects.filter(
            tests__test_type=TestType.INDIVIDUAL
        ).distinct(),
        label=_("Vælg deltests"),
        widget=forms.CheckboxSelectMultiple(),
    )

    is_immediate = forms.BooleanField(
        initial="y",
        required=True,
        label=_("Vælg starttidspunkt"),
        widget=forms.RadioSelect(choices=[("y", _("Start nu")), ("n", _("Planlæg"))]),
    )

    has_end = forms.BooleanField(
        initial="n",
        required=True,
        widget=forms.HiddenInput(),
    )

    start_datetime = DynamicField(
        forms.DateTimeField,
        required=lambda form: form.data.get("is_immediate") == "n",
        label=_("Start"),
        widget=HTML5DateWidget(),
    )

    end_datetime = DynamicField(
        forms.DateTimeField,
        required=lambda form: form.data.get("has_end") == "y",
        label=_("Slut"),
        widget=HTML5DateWidget(),
    )

    def __init__(self, teacher, *args, **kwargs):
        self.teacher = teacher
        super().__init__(*args, **kwargs)
        if not teacher.is_reading_supervisor:
            del self.fields["on_behalf_of_teacher"]
        self.instance.teacher = teacher
        self.period = (
            self.instance.planned_date_time.period
            if self.instance.planned_date_time
            else (None, None)
        )

    def clean_test_type(self):
        return TestType(self.cleaned_data["test_type"])

    def clean_start_datetime(self):
        start_datetime = self.cleaned_data["start_datetime"]
        if start_datetime is not None and start_datetime < timezone.now():
            raise ValidationError(_("Startdato kan ikke være i fortiden"))
        self.period = (start_datetime, self.period[1])
        return start_datetime

    def clean_end_datetime(self):
        start_datetime = self.cleaned_data.get("start_datetime")
        end_datetime = self.cleaned_data["end_datetime"]
        if end_datetime is not None and end_datetime < timezone.now():
            raise ValidationError(_("Slutdato kan ikke være i fortiden"))
        if (
            start_datetime is not None
            and end_datetime is not None
            and (end_datetime <= start_datetime)
        ):
            raise ValidationError(_("Slutdato kan ikke være før startdato"))
        self.period = (self.period[0], end_datetime)
        return end_datetime

    def clean(self):
        cleaned_data = super().clean()
        students = cleaned_data.get("students") or Student.objects.none()
        if cleaned_data["test_type"] == TestType.GROUP and not students:
            self.add_error("students", _("Vælg venligst mindst én elev"))
        if cleaned_data["test_type"] == TestType.INDIVIDUAL:
            if students.count() != 1:
                self.add_error("students", _("Vælg venligst én elev"))
            cleaned_data["student"] = students.first()
        # Populate keys used by `StartAssignmentView` and the Django `CreateView`
        cleaned_data["test"] = self._get_test(cleaned_data)
        cleaned_data["test_parts"] = self._get_test_parts(cleaned_data)
        # If `test_type` is `TestType.GROUP`, clear any `student`-related fields (and
        # vice versa.)
        if cleaned_data["test_type"] == TestType.GROUP:
            cleaned_data["student"] = None
            cleaned_data["student_test"] = None
            cleaned_data["student_test_parts"] = None
        elif cleaned_data["test_type"] == TestType.INDIVIDUAL:
            cleaned_data["klasse"] = None
            cleaned_data["class_test"] = None
            cleaned_data["class_test_parts"] = None
        else:
            pass  # pragma: no cover

    def save(self, commit=True):
        self.instance.planned_date_time = self.get_planned_date_time()
        self.instance.student = self.cleaned_data["student"]
        if self.cleaned_data["test"] is not None:
            self.instance.test = self.cleaned_data["test"]
        return super().save(commit=commit)

    @property
    def is_group(self):
        return self.data.get("test_type") in (None, TestType.GROUP)

    @property
    def is_test(self):
        return self.data.get("is_test_part") in (None, "test")

    @property
    def hide_start_datetime(self) -> bool:
        return self.data.get("is_immediate") in (None, "y")

    @property
    def hide_end_datetime(self) -> bool:
        if self.data.get("has_end") == "y":
            return False
        return self.data.get("end_datetime") in (None, "")

    @property
    def student_groups(self):
        selected = self["students"].value() or []
        class_pk = self["klasse"].value()
        classes = self.teacher.accessible_classes.order_by("name").prefetch_related(
            Prefetch("students", queryset=Student.objects.order_by("first_name"))
        )
        return [
            (klasse, selected if str(klasse.pk) == class_pk else [])
            for klasse in classes
        ]

    def get_planned_date_time(self):
        if self.period is None or self.cleaned_data["start_datetime"] is None:
            return None
        return PlannedDateTime.objects.create(period=self.period)

    def _get_test(self, cleaned_data):
        if cleaned_data["is_test_part"] == "test":
            test_type = cleaned_data.get("test_type")
            if (
                test_type == TestType.GROUP
                and cleaned_data.get("klasse")
                and cleaned_data.get("class_test")
            ):
                return cleaned_data["class_test"]
            elif (
                test_type == TestType.INDIVIDUAL
                and cleaned_data.get("student")
                and cleaned_data.get("student_test")
            ):
                return cleaned_data["student_test"]
            else:
                return None  # pragma: no cover
        return None

    def _get_test_parts(self, cleaned_data):
        if cleaned_data["is_test_part"] == "part":
            test_type = cleaned_data.get("test_type")
            if (
                test_type == TestType.GROUP
                and cleaned_data.get("klasse")
                and cleaned_data.get("class_test_parts")
            ):
                return cleaned_data["class_test_parts"]
            elif (
                test_type == TestType.INDIVIDUAL
                and cleaned_data.get("student")
                and cleaned_data.get("student_test_parts")
            ):
                return cleaned_data["student_test_parts"]
            else:
                return None  # pragma: no cover
        return None


class TestPersonWidget(HeavySelect2Widget):
    data_view = "dysleksi:select2_cpr_search"


class StartDyslexiaTestForm(DynamicFormMixin, CPRLookupMixin, forms.ModelForm):
    class Meta:
        model = TestAssignment
        exclude = ("teacher", "student", "student_subset")

    test_person = CharField(
        required=True,
        label=_("Vælg testdeltager"),
        widget=TestPersonWidget(
            attrs={
                "data-theme": "bootstrap-5",
                "data-placeholder": _("Søg efter navn eller CPR-nummer"),
            }
        ),
    )

    test = DynamicField(
        ModelChoiceField,
        queryset=lambda form: (
            Test.objects.filter(test_type=TestType.DYSLEXIA).order_by("pk")
        ),
        label=_("Test"),
        widget=TestSelect(),
    )

    def __init__(self, test_leader, *args, **kwargs):
        self.test_leader = test_leader
        super().__init__(*args, **kwargs)
        self.instance.teacher = test_leader

    def clean_test_person(self):
        cpr = self.cleaned_data["test_person"]
        try:
            return self._search_cpr_number(cpr)[0]
        except IndexError:
            raise ValidationError(_("Ingen person fundet for CPR-nummer"))

    def save(self, commit=True):
        cpr_person = self.cleaned_data["test_person"]
        defaults = {
            "cpr": cpr_person.cpr,
            "first_name": cpr_person.first_name,
            "last_name": cpr_person.last_name,
        }

        # Create or update `TestPerson`
        try:
            # Find existing `Student` with same CPR
            student = Student.objects.get(cpr=cpr_person.cpr)
        except Student.DoesNotExist:
            # Create or update `TestPerson` (without `Student`)
            defaults["username"] = cpr_person.cpr
            test_person, created = TestPerson.objects.update_or_create(
                cpr=cpr_person.cpr, defaults=defaults
            )
        else:
            # "Upgrade" `Student` to `TestPerson` by creating or updating a
            # `TestPerson` subclass instance for this student.
            defaults["username"] = student.username
            test_person, created = TestPerson.objects.update_or_create(
                student_ptr=student, defaults=defaults
            )
        self.instance.student = test_person
        logger.info("%s %r", "created" if created else "updated", test_person)

        # Create or update `ParentOrGuardian`
        parents = []
        for p in cpr_person.parents:
            try:
                parent = ParentOrGuardian.objects.get(cpr=p.cpr)
            except ParentOrGuardian.DoesNotExist:
                parent, created = ParentOrGuardian.objects.update_or_create(
                    username=p.cpr,
                    defaults={
                        "cpr": p.cpr,
                        "first_name": p.first_name,
                        "last_name": p.last_name,
                    },
                )
            else:
                parent, created = ParentOrGuardian.objects.update_or_create(
                    user_ptr=User.objects.get(cpr=p.cpr),
                    defaults={
                        "cpr": p.cpr,
                        "username": p.cpr,
                        "first_name": p.first_name,
                        "last_name": p.last_name,
                    },
                )

            parents.append(parent)

        if test_person.requires_consent_for(self.instance.test):
            assignment = super().save(commit=commit)
            consent_request = ConsentRequest.objects.create(
                assignment=assignment,
                requested_by=self.test_leader,
                test_person=test_person,
            )
            consent_request.recipients.set(parents)
            logger.info("created %r", consent_request)
            # TODO: send e-Boks message
            return assignment
        else:
            return super().save(commit=commit)  # pragma: no cover


class StatsFilterForm(forms.Form):
    school_year = forms.TypedChoiceField(coerce=int)
    school = ModelChoiceField(queryset=Institution.objects.none(), required=False)
    grades = forms.TypedMultipleChoiceField(
        choices=[(grade, f"{grade}. klasse") for grade in GRADES],
        coerce=int,
        required=False,
        initial=GRADES,
    )
    gender = forms.ChoiceField(
        choices=[
            ("total", _("Samlet")),
            ("split", _("Opdelt")),
            (Gender.FEMALE, Gender.FEMALE.label),
            (Gender.MALE, Gender.MALE.label),
        ],
        initial="split",
    )
    test_type = forms.ChoiceField(
        choices=[
            ("both", _("Begge")),
            (TestType.GROUP, _("Gruppetest")),
            (TestType.INDIVIDUAL, _("Individuel test")),
        ],
        initial="both",
    )
    untested = forms.BooleanField(required=False, initial=True)

    def __init__(self, institutions, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["school"].queryset = institutions.order_by("name")
        years = (
            Class.objects.filter(institution__in=institutions, level__in=GRADES)
            .values_list("school_year_start", flat=True)
            .distinct()
            .order_by("-school_year_start")
        )
        self.fields["school_year"].choices = [
            (year, f"{year}/{str(year + 1)[2:]}") for year in years
        ]
        self.fields["school_year"].initial = years.first()

    @cached_property
    def filters(self) -> dict:
        if self.is_bound and self.is_valid():
            return self.cleaned_data
        return {
            name: self.get_initial_for_field(field, name)
            for name, field in self.fields.items()
        }


class ConsentForm(DynamicFormMixin, forms.ModelForm):
    class Meta:
        model = ConsentResponse
        fields: list[str] = []

    confirm = DynamicField(
        forms.BooleanField,
        required=False,
        label=lambda form: _(
            "Jeg afgiver mit samtykke til at {name} (CPR {cpr}) må tage ordblindetest"
        ).format(
            name=form.consent_request.test_person.get_full_name(),
            cpr=form.consent_request.test_person.cpr,
        ),
    )

    def __init__(self, *args, **kwargs):
        self.consent_request = kwargs.pop("consent_request", None)
        self.given_by = kwargs.pop("given_by", None)
        super().__init__(*args, **kwargs)

    def save(self, commit=True):
        self.instance, _ = ConsentResponse.objects.update_or_create(
            request=self.consent_request,
            defaults={
                "given_by": self.given_by,
                "accepted": self.cleaned_data["confirm"],
            },
        )
        return self.instance
