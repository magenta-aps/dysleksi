from copy import copy
from itertools import count
from math import ceil
from typing import Callable, Collection, List, Tuple

from django.db.models import F, Func, QuerySet
from django.db.models.functions import Lower
from django.template import Context
from django.template.loader import get_template
from django.urls import reverse
from django.utils.formats import number_format
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django_tables2 import A, Column, DateTimeColumn, Table, TemplateColumn, tables

from dysleksi.models import (
    CategoryRange,
    Class,
    ClassTestStatus,
    Gender,
    QuestionType,
    Student,
    TestAssignment,
    TestAssignmentStatus,
    TestPart,
    TestType,
)
from dysleksi.utils import format_time


class NonOrderableTableMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(orderable=False, *args, **kwargs)


class HeaderlessTableMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(show_header=False, *args, **kwargs)


class ClassTable(Table):
    class Meta:
        model = Class
        fields: List[str] = []

    id = tables.Column(
        accessor=A("id"),
        verbose_name=_("ID"),
    )

    school_year_start = tables.Column(
        linkify=False,
        verbose_name=_("Årgang"),
    )

    name = tables.Column(
        linkify=False,
        verbose_name=_("Klasse"),
    )

    test_status = TemplateColumn(
        template_name="dysleksi/admin/table_columns/class_test_status.html",
        orderable=False,
        verbose_name=_("Teststatus"),
        extra_context={"ClassTestStatus": ClassTestStatus},
    )

    actions = TemplateColumn(
        template_name="dysleksi/admin/table_columns/class_actions.html",
        orderable=False,
        verbose_name=_("Handlinger"),
    )


class ClassStudentTable(Table):
    "Table used for listing all students in a given class"

    class Meta:
        model = Student
        fields: List[str] = []
        template_name = "dysleksi/admin/class/students_table.html"

    name = TemplateColumn(
        template_name="dysleksi/admin/table_columns/student_name_link.html",
        orderable=False,
        verbose_name=_("Navn"),
    )


class TestAssignmentTable(Table):
    class Meta:
        model = TestAssignment
        fields: List[str] = []

    school_year = tables.Column(
        accessor=A("school_year"),
        verbose_name=_("Skoleår"),
        orderable=True,
    )

    class_name = tables.Column(
        accessor=A("class_name"),
        verbose_name=_("Klasse"),
    )

    type = TemplateColumn(
        template_name="dysleksi/admin/table_columns/test_assignment_type.html",
        verbose_name=_("Test til"),
        extra_context={"TestType": TestType},
    )

    test = tables.Column(
        accessor=A("test__name"),
        verbose_name=_("Anvendelsestidspunkt"),
        attrs={
            "td": {
                "class": "truncate-cell",
                "title": lambda record: str(record.test),
            }
        },
    )

    status = TemplateColumn(
        template_name="dysleksi/admin/table_columns/test_assignment_status.html",
        verbose_name=_("Teststatus"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
    )

    period = TemplateColumn(
        template_name="dysleksi/admin/table_columns/test_assignment_period.html",
        orderable=True,
        verbose_name=_("Start- og slutdato"),
    )

    actions = TemplateColumn(
        template_name="dysleksi/admin/table_columns/test_assignment_actions.html",
        orderable=False,
        verbose_name=_("Handlinger"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
    )

    def order_type(
        self, queryset: QuerySet[TestAssignment, TestAssignment], is_descending: bool
    ):
        return self._order_queryset(queryset, F("test__test_type"), is_descending)

    def order_status(
        self, queryset: QuerySet[TestAssignment, TestAssignment], is_descending: bool
    ):
        return self._order_queryset(queryset, F("status"), is_descending)

    def order_period(
        self, queryset: QuerySet[TestAssignment, TestAssignment], is_descending: bool
    ):
        return self._order_queryset(
            queryset,
            Lower("planned_date_time__period"),  # order by start date
            is_descending,
        )

    def _order_queryset(
        self,
        queryset: QuerySet[TestAssignment, TestAssignment],
        attr: F | Func,
        is_descending: bool,
    ):
        return (
            queryset.order_by(
                attr.desc(nulls_last=True)
                if is_descending
                else attr.asc(nulls_last=True)
            ),
            True,
        )


class DyslexiaTestAssignmentTable(Table):
    class Meta:
        model = TestAssignment
        fields: list[str] = []

    name = tables.Column(
        accessor=A("student__get_full_name"),
        verbose_name=_("Testperson"),
        linkify=lambda record: reverse(
            "dysleksi:assignment_detail",
            kwargs={"pk": record.pk},
        ),
        order_by=[
            "student__first_name",
            "student__last_name",
        ],
    )

    cpr = tables.Column(
        accessor=A("student__cpr_formatted"),
        verbose_name=_("CPR-nummer"),
        order_by=["student__cpr"],
    )

    created = DateTimeColumn(
        verbose_name=_("Oprettet"),
        format="DATE_FORMAT",
        orderable=False,
    )

    status = TemplateColumn(
        template_name=(
            "dysleksi/admin/table_columns/dyslexia_test_assignment_status.html"
        ),
        verbose_name=_("Teststatus"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
    )

    actions = TemplateColumn(
        template_name="dysleksi/admin/table_columns/dyslexia_test_actions.html",
        verbose_name=_("Handlinger"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
        orderable=False,
    )


class DyslexiaTestAssignmentResultTable(Table):
    class Meta:
        model = TestAssignment
        fields: List[str] = []
        orderable = False

    student = tables.Column(
        accessor=A("student__get_full_name"),
        verbose_name=_("Testperson"),
    )

    test = tables.Column(
        accessor=A("test__name"),
        verbose_name=_("Test"),
    )

    start_date_time = DateTimeColumn(
        verbose_name=_("Startet"),
        format="DATETIME_FORMAT",
    )

    status = TemplateColumn(
        template_name="dysleksi/admin/table_columns/test_assignment_status.html",
        verbose_name=_("Teststatus"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
    )

    actions = TemplateColumn(
        template_name="dysleksi/admin/table_columns/dyslexia_test_actions.html",
        verbose_name=_("Handlinger"),
        extra_context={"TestAssignmentStatus": TestAssignmentStatus},
    )


class TestAssignmentResultTable(TestAssignmentTable):
    class Meta(TestAssignmentTable.Meta):
        exclude = ("status",)


class TestResultTable(Table):

    class Meta:
        attrs = {"class": "table table-first-col-bordered"}

    def __init__(self, *args, **kwargs):
        super().__init__(
            template_name="dysleksi/admin/test_responses/group/table.html",
            *args,
            **kwargs,
        )

    student = TemplateColumn(
        template_name="dysleksi/admin/test_responses/group/student_name.html",
        verbose_name=_("Elev"),
        footer=_("Gennemsnit"),
        order_by=["student__first_name", "student__last_name"],
    )

    def as_html(self, request):
        """
        Render the table to an HTML table, adding `request` to the context.
        """
        # reset counter for new rendering
        self._counter = count()
        template = get_template(self.template_name)

        context = {"table": self, "request": request}

        self.before_render(request)
        return template.render(context, request)


class FooterColumnMixin(Column):
    def __init__(
        self,
        footer_template_name: str,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.footer_template_name = footer_template_name

    def get_footer_value(self, bound_column, table):
        # Override in subclasses
        return None  # pragma: no cover

    def get_footer_additional_context(self, bound_column, table):
        # Render footer
        additional_context = {
            "default": bound_column.default,
            "column": bound_column,
            "value": self.get_footer_value(bound_column, table),
        }
        if hasattr(self, "extra_context"):
            additional_context.update(self.extra_context)
        return additional_context

    def render_footer(self, bound_column, table):
        context = getattr(table, "context", Context())
        additional_context = self.get_footer_additional_context(bound_column, table)
        with context.update(additional_context):
            return get_template(self.footer_template_name).render(context.flatten())


class TestResultColumn(FooterColumnMixin, TemplateColumn):

    def __init__(
        self,
        average_value_modifier: Callable | None = None,
        subgroups: List[CategoryRange] | None = None,
        assignment: TestAssignment | None = None,
        part: TestPart | None = None,
        total_answers: int = 0,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.average_value_modifier = average_value_modifier
        self.subgroups = subgroups
        self.assignment = assignment
        self.part = part
        # Antallet af besvarede spørgsmål i denne deltest for hele klassen
        self.total_answers = total_answers

    def get_footer_value(self, bound_column, table):
        count = len(table.data)
        if count > 0:
            total = sum(bound_column.accessor.resolve(row) for row in table.data)
            value = total / count
        else:
            value = None

        if self.average_value_modifier:
            value = self.average_value_modifier(value)
        return value

    def value(self, value):
        return value


class PercentageColumn(Column):
    def render(self, value):
        return f"{int(value * 100)}%"

    def value(self, value):
        return value


class PartResultTable(Table):
    student = Column(
        verbose_name=_("Elev"),
        accessor=A("testresponse__student"),
        linkify=lambda record: reverse(
            "dysleksi:test_assignment_part_result",
            kwargs={
                "assignment_pk": record.testresponse.assignment_id,
                "testpart_pk": record.testpart_id,
                "testresponse_pk": record.testresponse_id,
            },
        ),
        order_by=[
            "testresponse__student__first_name",
            "testresponse__student__last_name",
        ],
    )
    responses_count = Column(
        verbose_name=_("Forsøgte"),
        accessor=A("responses_count"),
    )
    correct_count = Column(
        verbose_name=_("Rigtige"),
        accessor=A("correct_count"),
    )
    almost_correct_count = Column(
        verbose_name=_("Næsten rigtige"),
        accessor=A("almost_correct_count"),
    )
    correct_proportion = PercentageColumn(
        verbose_name=_("Rigtighedsprocent"),
        accessor=A("correct_proportion"),
    )
    normscore = TemplateColumn(
        verbose_name=_("Normscore (0-100)"),
        template_name="dysleksi/admin/part_responses/group/normscore_bar.html",
        accessor=A("correct_percentage"),
    )

    def render_student(self, value, record):
        return value.get_full_name()

    def value_normscore(self, value):
        return value


class EmptyColumn(Column):

    def __init__(self, *args, **kwargs):
        super().__init__(orderable=False, *args, **kwargs)

    empty_values = ()

    def header(self):
        return ""

    def render(self, value):
        return ""


class StudentTestResponseTable(NonOrderableTableMixin, Table):

    data_category = Column(verbose_name="", footer=_("Bedømmelse"))

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            template_name="dysleksi/admin/test_response/table.html",
            **kwargs,
        )


def column_group(
    group_label: str, *columns: Tuple[str, Column]
) -> Collection[Tuple[str, Column]]:
    group_dict = {"label": group_label, "count": len(columns), "first": False}
    for key, column in columns:
        column.group = copy(group_dict)
    first_column = columns[0][1]
    first_column.group["first"] = True
    return columns


class StudentTestResultsColumn(FooterColumnMixin, Column):

    def __init__(self, footer_value: Callable, *args, **kwargs):
        self.footer_value = footer_value
        super().__init__(*args, **kwargs)

    def get_footer_value(self, bound_column, table):
        data = [bound_column.accessor.resolve(row) for row in table.data]
        return self.footer_value(data)


class AnswerByTimeResultsTable(NonOrderableTableMixin, HeaderlessTableMixin, Table):
    time_slot = Column()
    correct_count = Column(verbose_name=_("Rigtige"))

    def render_time_slot(self, value):
        lower, upper = value
        if lower is None and upper is None:
            return _("Alle")
        if lower is None:
            return _("Første {x} minutter").format(x=upper)
        if upper is None:
            return _("Sidste {x} minutter").format(x=lower)
        return _("{x} minutter til {y} minutter").format(x=lower, y=upper)


class ReadingWordLengthResultsTable(NonOrderableTableMixin, Table):
    word_length = Column(verbose_name=_("Ordlængde (ant. bogstaver)"))
    questions_count = Column(verbose_name=_("Opgaver"))
    correct_count = Column(verbose_name=_("Rigtige"))


class ReadingWordCountResultsTable(NonOrderableTableMixin, Table):
    word_count = Column(verbose_name=_("Sætningslængde (ant. ord)"))
    questions_count = Column(verbose_name=_("Opgaver"))
    correct_count = Column(verbose_name=_("Rigtige"))


class QuestionResponsesTable(NonOrderableTableMixin, Table):
    class Meta:
        attrs = {"class": "table testresponse-table"}

    counter = Column(
        verbose_name=_("Opg."),
        accessor="row_number",
        attrs={
            "th": {"class": "column-counter"},
            "td": {"class": "column-counter"},
        },
    )
    challenge_image = TemplateColumn(
        verbose_name=_("Billede"),
        template_name="dysleksi/admin/part_response/group/column_challenge.html",
        extra_context={"only_type": "image"},
        attrs={
            "th": {"class": "column-challenge-image"},
            "td": {"class": "column-challenge-image"},
        },
    )
    challenge_text = TemplateColumn(
        verbose_name=_("Ord"),
        template_name="dysleksi/admin/part_response/group/column_challenge.html",
        extra_context={"only_type": "text"},
        attrs={
            "th": {"class": "column-challenge-text"},
            "td": {"class": "column-challenge-text"},
        },
    )
    challenge_sound = TemplateColumn(
        verbose_name=_("Lyd"),
        template_name="dysleksi/admin/part_response/group/column_challenge.html",
        extra_context={"only_type": "sound"},
        attrs={
            "th": {"class": "column-challenge-sound"},
            "td": {"class": "column-challenge-sound"},
        },
    )
    challenge_sentence = Column(
        verbose_name=_("Sætning"),
        accessor="question__challenge__text",
        attrs={
            "th": {"class": "column-challenge-sentence"},
            "td": {"class": "column-challenge-sentence"},
        },
    )
    correct_answer = TemplateColumn(
        verbose_name=_("Rigtigt svar"),
        template_name="dysleksi/admin/part_response/group/column_correct.html",
        extra_context={"QuestionType": QuestionType},
        attrs={
            "th": {"class": "column-correct-answer"},
            "td": {"class": "column-correct-answer"},
        },
    )
    student_answer = TemplateColumn(
        verbose_name=_("Elevens svar"),
        template_name="dysleksi/admin/part_response/group/column_answer.html",
        extra_context={"QuestionType": QuestionType, "TestType": TestType},
        attrs={
            "th": {"class": "column-student-answer"},
            "td": {"class": "column-student-answer"},
        },
    )
    student_answer_time = Column(
        verbose_name=_("Tid"),
        accessor="finished_after",
        footer=lambda column, bound_column, table: table.render_student_answer_time(
            sum(bound_column.accessor.resolve(row) or 0 for row in table.data)
        ),
        attrs={
            "th": {"class": "column-student-answer-time"},
            "td": {"class": "column-student-answer-time"},
        },
    )
    note = TemplateColumn(
        verbose_name=_("Bemærkning"),
        template_name="dysleksi/admin/part_response/group/column_edit_note.html",
        attrs={
            "th": {"class": "column-edit-note"},
            "td": {"class": "column-edit-note"},
        },
    )

    def render_student_answer_time(self, value):
        # Convert ms to s
        return format_time(ceil(0.001 * value))


class AnswerTimeTable(NonOrderableTableMixin, HeaderlessTableMixin, Table):
    metric = Column()
    answer_time = Column()

    def render_answer_time(self, value):
        # Convert ms to s
        return format_time(ceil(0.001 * value))


class RiskColumn(Column):
    def __init__(self, test_type: TestType, **kwargs):
        self.test_type = test_type
        super().__init__(attrs={"td": {"class": f"col-{test_type}"}}, **kwargs)

    def percentage(self, value, record) -> str:
        tested = record[f"tested_{self.test_type}"]
        return (
            f"{number_format(round(100 * value / tested, 1), 1)} %" if tested else "–"
        )

    def render(self, value, record):
        return format_html(
            '{}<small class="d-block">{}</small>', self.percentage(value, record), value
        )

    def value(self, value, record):
        return f"{self.percentage(value, record)} ({value})"


class StatsTable(NonOrderableTableMixin, Table):
    class Meta:
        template_name = "dysleksi/admin/stats/table.html"
        row_attrs = {
            "data-grade": lambda record: record["grade"],
            "data-gender": lambda record: record["gender"],
        }

    test_package = Column(
        verbose_name=_("Anvendelsestidspunkt"), attrs={"td": {"class": "test-package"}}
    )
    gender = Column(verbose_name=_("Køn"))
    students = Column(verbose_name=_("Elever"))
    tested_group = Column(
        verbose_name=_("Gruppetest: testet"),
        attrs={"td": {"class": "col-group group-start"}},
    )
    at_risk_group = RiskColumn(TestType.GROUP, verbose_name=_("Gruppetest: risiko"))
    potential_group = RiskColumn(
        TestType.GROUP, verbose_name=_("Gruppetest: kan være i risiko")
    )
    ok_group = RiskColumn(TestType.GROUP, verbose_name=_("Gruppetest: ikke i risiko"))
    untested_group = Column(
        verbose_name=_("Gruppetest: ikke testet"),
        attrs={"td": {"class": "col-group col-untested"}},
    )
    tested_individual = Column(
        verbose_name=_("Individuel test: testet"),
        attrs={"td": {"class": "col-individual group-start"}},
    )
    at_risk_individual = RiskColumn(
        TestType.INDIVIDUAL, verbose_name=_("Individuel test: risiko")
    )
    potential_individual = RiskColumn(
        TestType.INDIVIDUAL, verbose_name=_("Individuel test: kan være i risiko")
    )
    ok_individual = RiskColumn(
        TestType.INDIVIDUAL, verbose_name=_("Individuel test: ikke i risiko")
    )
    untested_individual = Column(
        verbose_name=_("Individuel test: ikke testet"),
        attrs={"td": {"class": "col-individual col-untested"}},
    )

    def render_gender(self, value):
        return Gender(value).label if value in Gender else _("Alle")
