Glossary
========

What the words in these docs mean.

.. glossary::
   :sorted:

   Study
      A clinical trial in iMednet. Its **Study Key**, such as ``DEMO-STUDY``, is how commands and
      code refer to it.

   Subject
      A person who takes part in a Study. Each one has a **Subject Key**, such as ``SUBJ-001``.

   Site
      A hospital or clinic where Subjects are enrolled and seen.

   Form
      The page that Site staff fill in, for example Vital Signs. Its **Form Key**, such as
      ``F_VS``, is how commands refer to it.

   Variable
      One question on a Form, such as weight.

   Record
      One filled-in Form for one Subject.

   Record revision
      One saved version of a Record. It shows who changed the Record, when and why.

   Interval
      A planned point in the Study when Visits happen, such as Baseline or Month 1.

   Visit
      One time a Subject is seen, planned or not.

   Query
      A question raised about a value in a Record, to be answered and closed.

   Data Dictionary
      The description of every Form, Variable and allowed answer in a Study.

   Job
      Work that iMednet does in the background after you upload Records. You follow it with its
      **batch ID**.

   Coding
      A standard medical term matched to what was typed on a Form, for example from MedDRA.

   Profile
      Settings saved on your computer under one name, such as the Study to use and how to sign in.

   Simulation
      Made-up data that ships with ``imednet``. It needs no account and sends nothing to iMednet.

   PHI
      Protected health information: data that could identify a patient.

   SDTM
      Study Data Tabulation Model, the CDISC layout for Study data sent to regulators. It sorts
      data into domains, such as ``DM`` for demographics.

   ODM
      Operational Data Model, the CDISC file format for moving Study data and setup between
      systems.

   SDK
      The Python classes in ``imednet``.
