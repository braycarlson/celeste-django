# celeste-django

<p align="center">
    <em>A tool for testing a Django project with celeste.</em>
</p>

<p align="center">
    <a href="pyproject.toml"><img alt="python" src="https://img.shields.io/badge/python-3.12%2B-blue.svg?style=flat-square"></a>
    <a href="pyproject.toml"><img alt="django" src="https://img.shields.io/badge/django-4.2%2B-blue.svg?style=flat-square"></a>
</p>

<br>

celeste-django runs a Django project under deterministic simulation testing. The project is started in a virtual machine with gunicorn and PostgreSQL, and with Redis, RabbitMQ and Celery if the settings use them. A simulation defines the rules of a workload and the invariants that must be satisfied. Processes and connections are interrupted while the rules run, and the invariants are verified after a simulated power failure.
