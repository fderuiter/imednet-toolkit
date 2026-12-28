Use imednet in a validated process
==================================

.. index::
   ! validation
   ! validated
   ! gxp
   ! iq
   ! oq
   ! compliance

This page is for teams that must show that their software does what they need, for example under
21 CFR Part 11 or GxP rules. It lists what the project gives you and what you must do yourself.

.. important::

   ``imednet`` is not a validated product, and no vendor or regulator has certified it. It is a
   community project, not made or supported by iMednet. The licence gives no warranty. Your
   quality team decides if it fits your use.

What you get and what you must do
---------------------------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - The project gives you
     - You must do
   * - Fixed versions, with a :doc:`list of changes </reference/changelogs/index>` for each one
     - Choose one version, write it down and test again before you change it
   * - Signed proof of where the PyPI package was built
     - Check that proof and keep the result
   * - Automated tests that run before each release
     - Test your own tasks on your own test Study
   * - Made-up data that needs no account
     - Decide what a mistake could do to your Study, and how much testing that needs
   * - :doc:`Tools to review Record changes <audit_compliance>`
     - Write your procedures, train people and control who has keys

1. Decide what you will use it for
----------------------------------

Write one or two sentences for each task, such as "Save the Records of Study X as CSV each week".
Test only those tasks, and use only those tasks.

Tasks that only read are lower risk. These commands **change your Study**:

* ``imednet records create``, ``imednet records update`` and ``imednet records import``
* ``imednet subjects register``
* ``imednet workflows uat run``, which adds made-up Subjects and Records

Add ``--dry-run`` to any of them to check first without changing the Study.
``imednet veeva sync --apply`` changes your Veeva Vault. Without ``--apply``, it only shows a preview.

If you write Python, any script can change the Study. Have a second person review it.

2. Install one fixed version
----------------------------

.. code-block:: bash

   pip install "imednet[cli]==2.1.0"
   imednet --version

You should see ``imednet 2.1.0``. Save the full list of what was installed:

.. code-block:: bash

   pip freeze > installed.txt

To check that the package came from this project and was not changed, run this with
`uv <https://docs.astral.sh/uv/>`__:

.. code-block:: bash

   uvx pypi-attestations verify pypi --repository https://github.com/fderuiter/imednet-toolkit pypi:imednet-2.1.0-py3-none-any.whl

It prints ``OK`` and the file name.

Some features need the :ref:`source install <install-from-source>`. It follows the newest code, so
write down the commit you used. ``git rev-parse HEAD`` shows it.

3. Test it with made-up data
----------------------------

These checks need no account. Save the output of each one.

.. list-table::
   :header-rows: 1
   :widths: 60 40

   * - Run
     - Expect
   * - ``imednet studies list --simulation``
     - ``Found 3 studies:``
   * - ``imednet subjects list DEMO-STUDY --simulation``
     - One Subject, ``SUBJ-001``, at ``North Site``
   * - ``imednet records list DEMO-STUDY --simulation``
     - ``Found 3 records:``
   * - ``imednet record-revisions list DEMO-STUDY --simulation``
     - ``Found 3 record revisions:``
   * - ``imednet records list`` with no Study
     - An error. Nothing is read

This shows that the program runs on your computer. It does not show that it works with your Study.

4. Test it with your test Study
-------------------------------

Set your keys as in :ref:`Use your own data <connect-your-account>`. Use a test Study with no real
patients. For each task from step 1:

#. Write down what you expect, before you run it.
#. Run the task.
#. Compare the result with what iMednet shows on screen. Check the number of Records and some values.
#. For uploads, try a file with a mistake too. Check that the Job reports it.
#. Save the command, the output, the date and your name. Do not save your keys.

5. Keep it under control
------------------------

* Give each person or task its own keys. Remove keys that nobody uses.
* Before you update, read the :doc:`list of changes </reference/changelogs/index>`. Then repeat
  steps 2 to 4.
* Keep exported files where only the right people can open them. They can hold patient data.

What imednet does not do
------------------------

* It has no electronic signatures.
* It does not keep a log of the commands that people run. If you need one, save the output yourself.
* The Record history comes from iMednet. ``imednet`` only reads it.

Proof you can keep
------------------

* The `test results for each change <https://github.com/fderuiter/imednet-toolkit/actions>`__. GitHub
  deletes old ones, so save what you need.
* The `release notes <https://github.com/fderuiter/imednet-toolkit/releases>`__.
* The :doc:`package support and release rules </reference/compatibility>`.
* The :doc:`accessibility statement </reference/VPAT>`.
