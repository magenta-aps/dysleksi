# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from datetime import date

from django.core.management.base import BaseCommand

from dysleksi.models import (
    GRADES,
    Class,
    Institution,
    ParentOrGuardian,
    ReadingSupervisor,
    Student,
    Teacher,
    TestLeader,
    TestPerson,
)


class Command(BaseCommand):
    def handle(self, *args, **options):

        school, _ = Institution.objects.get_or_create(name="TestSkolen", number="1234")

        # Create teacher who is in idp
        teacher, created = Teacher.objects.update_or_create(
            username="0222222222",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Lærer",
                "last_name": "Lærersen",
                "cpr": "0222222222",
                "institution": school,
                "uniid": "0222222222",
            },
        )
        if created:
            teacher.set_password("lærer")
            teacher.save()

        # Create teacher who is not in idp (for easy-access on an ipad)
        teacher2, created = Teacher.objects.update_or_create(
            username="lærer",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Lærer",
                "last_name": "Lærersen",
                "cpr": "0222222223",
                "institution": school,
                "uniid": "0222222223",
            },
        )
        if created:
            teacher2.set_password("lærer")
            teacher2.save()

        # Create teacher who is also an admin (to access Django admin *and* teacher UI)
        teacher3, created = Teacher.objects.update_or_create(
            username="admin",
            defaults={
                "is_staff": True,
                "is_superuser": True,
                "first_name": "Admin",
                "last_name": "Adminsen",
                "cpr": "0222222224",
                "institution": school,
                "uniid": "0222222224",
            },
        )
        if created:
            teacher3.set_password("admin")
            teacher3.save()

        # Create læsevejleder, who can see all classes at the school
        reading_supervisor, created = ReadingSupervisor.objects.update_or_create(
            username="læsevejleder",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Læsevejleder",
                "last_name": "Vejledersen",
                "cpr": "0222222225",
                "uniid": "0222222225",
            },
        )
        if created:
            reading_supervisor.set_password("læsevejleder")
            reading_supervisor.save()
        reading_supervisor.institutions.add(school)

        # Create test leader and test person for the dyslexia test
        test_leader, created = TestLeader.objects.update_or_create(
            username="testleder",
            defaults={"first_name": "Test", "last_name": "Ledersen"},
        )
        if created:
            test_leader.set_password("testleder")
            test_leader.save()

        test_person, created = TestPerson.objects.update_or_create(
            username="voksen",
            defaults={
                "first_name": "Voksen",
                "last_name": "Testperson",
                "cpr": "0201221111",  # Born 1922
                "uniid": "0201221111",
            },
        )
        if created:
            test_person.set_password("voksen")
            test_person.save()

        test_person, created = TestPerson.objects.update_or_create(
            username="testperson",
            defaults={
                "first_name": "Test",
                "last_name": "Person",
                "cpr": "0101229999",  # Born 2022
                "uniid": "0101229999",
            },
        )
        if created:
            test_person.set_password("testperson")
            test_person.save()

        parent_or_guardian, created = ParentOrGuardian.objects.update_or_create(
            username="parent_or_guardian",
            defaults={
                "first_name": "Parent",
                "last_name": "Or Guardian",
                "cpr": "0101221111",  # Born 1922
                "uniid": "0101221111",
            },
        )
        if created:
            parent_or_guardian.set_password("parent_or_guardian")
            parent_or_guardian.save()

        # Create student who is in idp
        student, created = Student.objects.update_or_create(
            username="0101229998",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Elev",
                "last_name": "Elevsen",
                "cpr": "0101229998",  # Born 2022
                "institution": school,
                "uniid": "1a2b3c4d5e",
            },
        )
        if created:
            student.set_password("elev")

        # Create dummy student
        student2, created = Student.objects.update_or_create(
            username="0101229997",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Elev2",
                "last_name": "Elevsen",
                "cpr": "0101229997",  # Born 2022
                "institution": school,
                "uniid": "1a3b5c7d9e",
            },
        )
        if created:
            student2.set_password("elev2")

        # Create student who is not in idp (for easy-access on an ipad)
        student3, created = Student.objects.update_or_create(
            username="elev",
            defaults={
                "is_staff": False,
                "is_superuser": False,
                "first_name": "Steve",
                "last_name": "Jobs",
                "cpr": "0101229996",  # Born 2022
                "institution": school,
            },
        )
        if created:
            student3.set_password("elev")
            student3.save()

        # create some more students for group-test-testing
        group_test_students = []
        for student_id in range(35):

            group_test_student, created = Student.objects.update_or_create(
                username=f"elev{student_id}",
                defaults={
                    "is_staff": False,
                    "is_superuser": False,
                    "first_name": f"Dummy{student_id}",
                    "last_name": f"Student{student_id}",
                    "cpr": f"01012299{student_id:02}",
                    "institution": school,
                },
            )
            if created:
                group_test_student.set_password(f"elev{student_id}")
                group_test_student.save()
            group_test_students.append(group_test_student)

        school_year_start = (
            date.today().year if date.today().month < 7 else date.today().year - 1
        )
        for classnumber in range(0, 7):
            for letter in ("A", "B", "C"):
                c, _ = Class.objects.get_or_create(
                    group_id=f"{classnumber}_{letter}_"
                    f"{school.name}_{school_year_start}",
                    defaults={
                        "school_year_start": school_year_start,
                        "name": f"{classnumber}.{letter}",
                        "is_main": True,
                        "institution": school,
                        "level": classnumber,
                    },
                )
                c.teachers.set([teacher, teacher3])
                # Populate the statistics of the læsevejleder
                if classnumber in GRADES:
                    for n in range(8):
                        stats_student, _ = Student.objects.update_or_create(
                            username=f"elev_{classnumber}{letter}_{n}",
                            defaults={
                                "first_name": f"Elev {classnumber}.{letter}",
                                "last_name": str(n),
                                "cpr": f"01010{classnumber}{'ABC'.index(letter)}{n:03}",
                                "institution": school,
                            },
                        )
                        c.students.add(stats_student)

        # More schools and school years for the filters of the statistics
        for i, name in enumerate(("Nuuk Skole", "Sisimiut Skole", "Ilulissat Skole")):
            other_school, _ = Institution.objects.get_or_create(
                name=name, number=f"900{i}"
            )
            reading_supervisor.institutions.add(other_school)
            for year in (school_year_start - 1, school_year_start):
                for grade in GRADES:
                    c, _ = Class.objects.get_or_create(
                        group_id=f"{grade}_A_{name}_{year}",
                        institution=other_school,
                        school_year_start=year,
                        defaults={
                            "name": f"{grade}.A",
                            "is_main": True,
                            "level": grade,
                        },
                    )
                    c.teachers.add(teacher3)
                    for n in range(4):
                        stats_student, _ = Student.objects.update_or_create(
                            username=f"elev_{i}_{year}_{grade}_{n}",
                            defaults={
                                "first_name": f"Elev {grade}.A",
                                "last_name": name,
                                "cpr": f"0202{i}{year % 10}{grade}{n:03}",
                                "institution": other_school,
                            },
                        )
                        c.students.add(stats_student)

        # Add students to classes

        secondary_class, _ = Class.objects.get_or_create(
            group_id=f"Dansk_1_{school.name}_{school_year_start}",
            school_year_start=school_year_start,
            name="Dansk 1",
            is_main=False,
            institution=school,
        )
        secondary_class.teachers.set([teacher, teacher2, teacher3])

        for name in ("Matematik 1", "Engelsk 1"):
            Class.objects.get_or_create(
                group_id=f"{name}_{school.name}_{school_year_start}",
                school_year_start=school_year_start,
                name=name,
                is_main=False,
                institution=school,
            )[0].teachers.add(teacher2)

        klasse = Class.objects.get(
            institution=school, school_year_start=school_year_start, name="2.A"
        )
        klasse.students.add(student)

        klasse = Class.objects.get(
            institution=school, school_year_start=school_year_start, name="0.B"
        )
        klasse.students.add(student2)

        klasse = Class.objects.get(
            institution=school, school_year_start=school_year_start, name="0.C"
        )
        klasse.students.add(student3)
        klasse.teachers.add(teacher2)
        secondary_class.students.add(student3)

        for group_test_student in group_test_students:
            klasse.students.add(group_test_student)
            secondary_class.students.add(group_test_student)
