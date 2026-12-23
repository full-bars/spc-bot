from utils.dependency_check import outdated_requirements


def test_reports_only_installed_packages_outside_their_range(tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("# comment\npytest>=999\npackaging>=1  # fine\nnot-a-real-package>=1\n")
    problems = outdated_requirements(requirements)
    assert len(problems) == 1 and problems[0].startswith("pytest ")
