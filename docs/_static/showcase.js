/**
 * Interactive Showcase & Simulation Scenario Explorer for iMednet Documentation Portal
 * Deterministic simulation preview viewer with preloaded Study, Form, Variable,
 * Record, and Query fixtures, persona tabs, tabular DataFrame rendering,
 * raw JSON viewer, and WCAG 2.1 AA accessibility.
 */

(function () {
    "use strict";

    // -------------------------------------------------------------------------
    // Preloaded Deterministic Simulation Datasets (De-identified synthetic data; Zero PHI)
    // -------------------------------------------------------------------------
    const MOCK_DATA = {
        studies: [
            {
                sponsorKey: "ACME-SPONSOR",
                studyKey: "STUDY",
                studyId: 1003,
                studyName: "Benchmark Validation Study",
                studyDescription: "Benchmark simulated study",
                studyType: "Observational",
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                lastUpdated: "2026-01-15T12:00:00Z"
            },
            {
                sponsorKey: "ACME-SPONSOR",
                studyKey: "DEMO-STUDY",
                studyId: 1001,
                studyName: "Demo Oncology Study",
                studyDescription: "Simulated oncology biomarker study",
                studyType: "Interventional",
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                lastUpdated: "2026-01-15T12:00:00Z"
            },
            {
                sponsorKey: "ACME-SPONSOR",
                studyKey: "MY_STUDY",
                studyId: 1002,
                studyName: "Primary Clinical Study",
                studyDescription: "Primary simulated clinical investigation",
                studyType: "Interventional",
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                lastUpdated: "2026-01-15T12:00:00Z"
            }
        ],
        formsCatalog: [
            {
                studyKey: "STUDY",
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                formType: "Standard",
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                disabled: false,
                eproForm: false,
                allowCopy: false,
                embeddedLog: false,
                enforceOwnership: false,
                otherForms: false,
                userAgreement: false,
                lastUpdated: "2026-01-15T12:00:00Z",
                subjectRecordReport: false,
                unscheduledVisit: false
            },
            {
                studyKey: "STUDY",
                formId: 301,
                formKey: "F_DM",
                formName: "Demographics",
                formType: "Enrollment",
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                disabled: false,
                eproForm: false,
                allowCopy: false,
                embeddedLog: false,
                enforceOwnership: false,
                otherForms: false,
                userAgreement: false,
                lastUpdated: "2026-01-15T12:00:00Z",
                subjectRecordReport: true,
                unscheduledVisit: false
            },
            {
                studyKey: "STUDY",
                formId: 303,
                formKey: "F_AE",
                formName: "Safety Observations",
                formType: "Standard",
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                disabled: false,
                eproForm: false,
                allowCopy: true,
                embeddedLog: false,
                enforceOwnership: false,
                otherForms: false,
                userAgreement: false,
                lastUpdated: "2026-01-15T12:00:00Z",
                subjectRecordReport: false,
                unscheduledVisit: true
            },
            {
                studyKey: "STUDY",
                formId: 304,
                formKey: "F_LB",
                formName: "Laboratory Findings",
                formType: "Standard",
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-15T12:00:00Z",
                disabled: false,
                eproForm: false,
                allowCopy: false,
                embeddedLog: false,
                enforceOwnership: false,
                otherForms: false,
                userAgreement: false,
                lastUpdated: "2026-01-15T12:00:00Z",
                subjectRecordReport: false,
                unscheduledVisit: false
            }
        ],
        variables: [
            {
                studyKey: "STUDY",
                variableId: 801,
                variableType: "Number",
                variableName: "V_AGE",
                sequence: 1,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 301,
                formKey: "F_DM",
                formName: "Demographics",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Age",
                variableOid: "VAR-801"
            },
            {
                studyKey: "STUDY",
                variableId: 802,
                variableType: "Coded",
                variableName: "V_GENDER",
                sequence: 2,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 301,
                formKey: "F_DM",
                formName: "Demographics",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Gender",
                variableOid: "VAR-802"
            },
            {
                studyKey: "STUDY",
                variableId: 803,
                variableType: "Float",
                variableName: "V_WEIGHT",
                sequence: 3,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Weight",
                variableOid: "VAR-803"
            },
            {
                studyKey: "STUDY",
                variableId: 809,
                variableType: "Text",
                variableName: "vsTest",
                sequence: 9,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Vital Signs Test Name",
                variableOid: "VAR-809"
            },
            {
                studyKey: "STUDY",
                variableId: 811,
                variableType: "Float",
                variableName: "vsResult",
                sequence: 11,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Vital Signs Result",
                variableOid: "VAR-811"
            },
            {
                studyKey: "STUDY",
                variableId: 812,
                variableType: "Text",
                variableName: "vsUnit",
                sequence: 12,
                revision: 1,
                dateCreated: "2026-01-01T00:00:00Z",
                dateModified: "2026-01-01T00:00:00Z",
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                blinded: false,
                deleted: false,
                disabled: false,
                lastUpdated: "2026-01-01T00:00:00Z",
                label: "Vital Signs Units",
                variableOid: "VAR-812"
            }
        ],
        forms: {
            VS: {
                formId: 302,
                formKey: "F_VS",
                formName: "Vital Signs",
                formType: "Standard",
                variables: [
                    { variableName: "SUBJID", label: "Subject Identifier", variableType: "Text", sequence: 1, required: "Yes", format: "SUBX" },
                    {
                        variableName: "VISIT",
                        label: "Visit Name",
                        variableType: "Dropdown",
                        sequence: 2,
                        required: "Yes",
                        choices: [
                            { choiceText: "Baseline", choiceValue: "BASE", position: 1 },
                            { choiceText: "Follow-Up", choiceValue: "FU1", position: 2 }
                        ]
                    },
                    { variableName: "V_SYSBP", label: "Systolic Blood Pressure (mmHg)", variableType: "Integer", sequence: 3, required: "Yes", precision: "0" },
                    { variableName: "V_DIABP", label: "Diastolic Blood Pressure (mmHg)", variableType: "Integer", sequence: 4, required: "Yes", precision: "0" },
                    { variableName: "V_PULSE", label: "Pulse Rate (beats/min)", variableType: "Integer", sequence: 5, required: "Yes", precision: "0" },
                    { variableName: "V_WEIGHT", label: "Weight (kg)", variableType: "Float", sequence: 6, required: "Yes", precision: "1" },
                    { variableName: "V_TEMP", label: "Oral Temperature (°C)", variableType: "Float", sequence: 7, required: "No", precision: "1" }
                ],
                businessLogic: [
                    {
                        id: "BL-VS-001",
                        name: "Systolic Range Query",
                        type: "Query",
                        status: "Active",
                        form: "F_VS",
                        sequence: 1,
                        logic: {
                            operator: "OR",
                            conditions: [
                                { variable: "V_SYSBP", operator: "<", value: 70 },
                                { variable: "V_SYSBP", operator: ">", value: 240 }
                            ]
                        }
                    },
                    {
                        id: "BL-VS-002",
                        name: "Diastolic Exceeds Systolic",
                        type: "Form",
                        status: "Active",
                        form: "F_VS",
                        sequence: 2,
                        logic: {
                            conditions: [
                                { variable: "V_DIABP", operator: ">=", compareVariable: "V_SYSBP" }
                            ]
                        }
                    }
                ]
            },
            DM: {
                formId: 301,
                formKey: "F_DM",
                formName: "Demographics",
                formType: "Enrollment",
                variables: [
                    { variableName: "SUBJID", label: "Subject Identifier", variableType: "Text", sequence: 1, required: "Yes", format: "SUBX" },
                    { variableName: "V_AGE", label: "Age at Screening", variableType: "Integer", sequence: 2, required: "Yes", precision: "0" },
                    {
                        variableName: "V_GENDER",
                        label: "Biological Sex",
                        variableType: "Radio",
                        sequence: 3,
                        required: "Yes",
                        choices: [
                            { choiceText: "Female", choiceValue: "Female", position: 1 },
                            { choiceText: "Male", choiceValue: "Male", position: 2 },
                            { choiceText: "Other", choiceValue: "Other", position: 3 }
                        ]
                    },
                    {
                        variableName: "V_RACE",
                        label: "Race Category",
                        variableType: "Dropdown",
                        sequence: 4,
                        required: "Yes",
                        choices: [
                            { choiceText: "White", choiceValue: "WHITE", position: 1 },
                            { choiceText: "Asian", choiceValue: "ASIAN", position: 2 },
                            { choiceText: "Black", choiceValue: "BLACK", position: 3 }
                        ]
                    },
                    {
                        variableName: "V_ARM",
                        label: "Planned Arm",
                        variableType: "Dropdown",
                        sequence: 5,
                        required: "Yes",
                        choices: [
                            { choiceText: "Arm A", choiceValue: "ARM-A", position: 1 },
                            { choiceText: "Arm B", choiceValue: "ARM-B", position: 2 },
                            { choiceText: "Placebo", choiceValue: "PLACEBO", position: 3 }
                        ]
                    }
                ],
                businessLogic: [
                    {
                        id: "BL-DM-001",
                        name: "Adult Eligibility Check",
                        type: "Form",
                        status: "Active",
                        form: "F_DM",
                        sequence: 1,
                        logic: {
                            conditions: [
                                { variable: "V_AGE", operator: "<", value: 18 }
                            ]
                        }
                    }
                ]
            },
            AE: {
                formId: 303,
                formKey: "F_AE",
                formName: "Safety Observations",
                formType: "Standard",
                variables: [
                    { variableName: "SUBJID", label: "Subject Identifier", variableType: "Text", sequence: 1, required: "Yes", format: "SUBX" },
                    { variableName: "V_AETERM", label: "Reported Observation Term", variableType: "Text", sequence: 2, required: "Yes" },
                    { variableName: "V_AESTDTC", label: "Start Date", variableType: "Date/Time Precision", sequence: 3, required: "Yes", format: "YYYY-MM-DD" },
                    {
                        variableName: "V_AESEV",
                        label: "Severity Grade",
                        variableType: "Radio",
                        sequence: 4,
                        required: "Yes",
                        choices: [
                            { choiceText: "Mild", choiceValue: "MILD", position: 1 },
                            { choiceText: "Moderate", choiceValue: "MODERATE", position: 2 },
                            { choiceText: "Severe", choiceValue: "SEVERE", position: 3 }
                        ]
                    },
                    { variableName: "V_AESER", label: "Serious Safety Indicator", variableType: "Checkbox", sequence: 5, required: "Yes" },
                    {
                        variableName: "V_AEREL",
                        label: "Causality Relationship",
                        variableType: "Dropdown",
                        sequence: 6,
                        required: "Yes",
                        choices: [
                            { choiceText: "Related", choiceValue: "RELATED", position: 1 },
                            { choiceText: "Possible", choiceValue: "POSSIBLE", position: 2 },
                            { choiceText: "Unrelated", choiceValue: "UNRELATED", position: 3 }
                        ]
                    }
                ],
                businessLogic: [
                    {
                        id: "BL-AE-001",
                        name: "Severe Observation Review",
                        type: "Query",
                        status: "Active",
                        form: "F_AE",
                        sequence: 1,
                        logic: {
                            conditions: [
                                { variable: "V_AESEV", operator: "==", value: "SEVERE" }
                            ]
                        }
                    }
                ]
            },
            LB: {
                formId: 304,
                formKey: "F_LB",
                formName: "Laboratory Findings",
                formType: "Standard",
                variables: [
                    { variableName: "SUBJID", label: "Subject Identifier", variableType: "Text", sequence: 1, required: "Yes", format: "SUBX" },
                    { variableName: "V_LBTEST", label: "Analyte Test Name", variableType: "Text", sequence: 2, required: "Yes" },
                    { variableName: "V_LBORRES", label: "Numeric Result", variableType: "Float", sequence: 3, required: "Yes", precision: "2" },
                    { variableName: "V_LBORRESU", label: "Standard Unit", variableType: "Text", sequence: 4, required: "Yes" },
                    {
                        variableName: "V_LBNRIND",
                        label: "Normal Range Indicator",
                        variableType: "Dropdown",
                        sequence: 5,
                        required: "Yes",
                        choices: [
                            { choiceText: "Normal", choiceValue: "NORMAL", position: 1 },
                            { choiceText: "Low", choiceValue: "LOW", position: 2 },
                            { choiceText: "High", choiceValue: "HIGH", position: 3 }
                        ]
                    }
                ],
                businessLogic: [
                    {
                        id: "BL-LB-001",
                        name: "Non-Positive Result Check",
                        type: "Form",
                        status: "Active",
                        form: "F_LB",
                        sequence: 1,
                        logic: {
                            conditions: [
                                { variable: "V_LBORRES", operator: "<=", value: 0 }
                            ]
                        }
                    }
                ]
            }
        },
        records: {
            VS: [
                {
                    recordId: 602,
                    recordOid: "REC-602",
                    studyKey: "STUDY",
                    subjectId: 201,
                    subjectOid: "SUBJ-201",
                    subjectKey: "SUB1",
                    siteId: 101,
                    formId: 302,
                    formKey: "F_VS",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Complete",
                    deleted: false,
                    dateCreated: "2026-01-10T09:35:00Z",
                    dateModified: "2026-01-10T09:35:00Z",
                    lastUpdated: "2026-01-10T09:35:00Z",
                    keywords: [],
                    recordData: { V_SYSBP: 122, V_DIABP: 78, V_PULSE: 68, V_WEIGHT: 68.5 }
                },
                {
                    recordId: 603,
                    recordOid: "REC-603",
                    studyKey: "STUDY",
                    subjectId: 202,
                    subjectOid: "SUBJ-202",
                    subjectKey: "SUB2",
                    siteId: 101,
                    formId: 302,
                    formKey: "F_VS",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Complete",
                    deleted: false,
                    dateCreated: "2026-01-11T10:15:00Z",
                    dateModified: "2026-01-11T10:15:00Z",
                    lastUpdated: "2026-01-11T10:15:00Z",
                    keywords: [],
                    recordData: { V_SYSBP: 138, V_DIABP: 86, V_PULSE: 74, V_WEIGHT: 74.2 }
                },
                {
                    recordId: 604,
                    recordOid: "REC-604",
                    studyKey: "STUDY",
                    subjectId: 203,
                    subjectOid: "SUBJ-203",
                    subjectKey: "SUB3",
                    siteId: 102,
                    formId: 302,
                    formKey: "F_VS",
                    intervalId: 502,
                    visitId: 402,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-12T14:20:00Z",
                    dateModified: "2026-01-12T14:50:00Z",
                    lastUpdated: "2026-01-12T14:50:00Z",
                    keywords: [],
                    recordData: { V_SYSBP: 118, V_DIABP: 74, V_PULSE: 62, V_WEIGHT: 64.0 }
                },
                {
                    recordId: 605,
                    recordOid: "REC-605",
                    studyKey: "STUDY",
                    subjectId: 204,
                    subjectOid: "SUBJ-204",
                    subjectKey: "SUB4",
                    siteId: 102,
                    formId: 302,
                    formKey: "F_VS",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Complete",
                    deleted: false,
                    dateCreated: "2026-01-13T08:40:00Z",
                    dateModified: "2026-01-13T08:40:00Z",
                    lastUpdated: "2026-01-13T08:40:00Z",
                    keywords: [],
                    recordData: { V_SYSBP: 144, V_DIABP: 92, V_PULSE: 82, V_WEIGHT: 81.3 }
                }
            ],
            DM: [
                {
                    recordId: 601,
                    recordOid: "REC-601",
                    studyKey: "STUDY",
                    subjectId: 201,
                    subjectOid: "SUBJ-201",
                    subjectKey: "SUB1",
                    siteId: 101,
                    formId: 301,
                    formKey: "F_DM",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Complete",
                    deleted: false,
                    dateCreated: "2026-01-10T09:30:00Z",
                    dateModified: "2026-01-10T09:30:00Z",
                    lastUpdated: "2026-01-10T09:30:00Z",
                    keywords: [],
                    recordData: { V_AGE: 45, V_GENDER: "Female", V_RACE: "WHITE", V_ARM: "ARM-A" }
                },
                {
                    recordId: 612,
                    recordOid: "REC-612",
                    studyKey: "STUDY",
                    subjectId: 202,
                    subjectOid: "SUBJ-202",
                    subjectKey: "SUB2",
                    siteId: 101,
                    formId: 301,
                    formKey: "F_DM",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Locked",
                    deleted: false,
                    dateCreated: "2026-01-11T10:00:00Z",
                    dateModified: "2026-01-11T10:00:00Z",
                    lastUpdated: "2026-01-11T10:00:00Z",
                    keywords: [],
                    recordData: { V_AGE: 61, V_GENDER: "Male", V_RACE: "ASIAN", V_ARM: "ARM-B" }
                },
                {
                    recordId: 613,
                    recordOid: "REC-613",
                    studyKey: "STUDY",
                    subjectId: 203,
                    subjectOid: "SUBJ-203",
                    subjectKey: "SUB3",
                    siteId: 102,
                    formId: 301,
                    formKey: "F_DM",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Locked",
                    deleted: false,
                    dateCreated: "2026-01-12T14:00:00Z",
                    dateModified: "2026-01-12T14:00:00Z",
                    lastUpdated: "2026-01-12T14:00:00Z",
                    keywords: [],
                    recordData: { V_AGE: 47, V_GENDER: "Female", V_RACE: "BLACK", V_ARM: "PLACEBO" }
                },
                {
                    recordId: 614,
                    recordOid: "REC-614",
                    studyKey: "STUDY",
                    subjectId: 204,
                    subjectOid: "SUBJ-204",
                    subjectKey: "SUB4",
                    siteId: 102,
                    formId: 301,
                    formKey: "F_DM",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Locked",
                    deleted: false,
                    dateCreated: "2026-01-13T08:15:00Z",
                    dateModified: "2026-01-13T08:15:00Z",
                    lastUpdated: "2026-01-13T08:15:00Z",
                    keywords: [],
                    recordData: { V_AGE: 58, V_GENDER: "Male", V_RACE: "WHITE", V_ARM: "ARM-A" }
                }
            ],
            AE: [
                {
                    recordId: 621,
                    recordOid: "REC-621",
                    studyKey: "STUDY",
                    subjectId: 202,
                    subjectOid: "SUBJ-202",
                    subjectKey: "SUB2",
                    siteId: 101,
                    formId: 303,
                    formKey: "F_AE",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-14T09:10:00Z",
                    dateModified: "2026-01-14T09:30:00Z",
                    lastUpdated: "2026-01-14T09:30:00Z",
                    keywords: [],
                    recordData: { V_AETERM: "Headache mild", V_AESTDTC: "2026-10-18", V_AESEV: "MILD", V_AESER: false, V_AEREL: "POSSIBLE" }
                },
                {
                    recordId: 622,
                    recordOid: "REC-622",
                    studyKey: "STUDY",
                    subjectId: 204,
                    subjectOid: "SUBJ-204",
                    subjectKey: "SUB4",
                    siteId: 102,
                    formId: 303,
                    formKey: "F_AE",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-14T13:05:00Z",
                    dateModified: "2026-01-14T13:20:00Z",
                    lastUpdated: "2026-01-14T13:20:00Z",
                    keywords: [],
                    recordData: { V_AETERM: "Nausea grade 1", V_AESTDTC: "2026-11-06", V_AESEV: "MILD", V_AESER: false, V_AEREL: "RELATED" }
                },
                {
                    recordId: 623,
                    recordOid: "REC-623",
                    studyKey: "STUDY",
                    subjectId: 201,
                    subjectOid: "SUBJ-201",
                    subjectKey: "SUB1",
                    siteId: 101,
                    formId: 303,
                    formKey: "F_AE",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-15T11:00:00Z",
                    dateModified: "2026-01-15T11:15:00Z",
                    lastUpdated: "2026-01-15T11:15:00Z",
                    keywords: [],
                    recordData: { V_AETERM: "Fatigue transient", V_AESTDTC: "2026-10-25", V_AESEV: "MODERATE", V_AESER: false, V_AEREL: "UNRELATED" }
                }
            ],
            LB: [
                {
                    recordId: 631,
                    recordOid: "REC-631",
                    studyKey: "STUDY",
                    subjectId: 201,
                    subjectOid: "SUBJ-201",
                    subjectKey: "SUB1",
                    siteId: 101,
                    formId: 304,
                    formKey: "F_LB",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-10T10:00:00Z",
                    dateModified: "2026-01-10T10:20:00Z",
                    lastUpdated: "2026-01-10T10:20:00Z",
                    keywords: [],
                    recordData: { V_LBTEST: "HEMOGLOBIN", V_LBORRES: 14.2, V_LBORRESU: "g/dL", V_LBNRIND: "NORMAL" }
                },
                {
                    recordId: 632,
                    recordOid: "REC-632",
                    studyKey: "STUDY",
                    subjectId: 202,
                    subjectOid: "SUBJ-202",
                    subjectKey: "SUB2",
                    siteId: 101,
                    formId: 304,
                    formKey: "F_LB",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-11T10:45:00Z",
                    dateModified: "2026-01-11T11:00:00Z",
                    lastUpdated: "2026-01-11T11:00:00Z",
                    keywords: [],
                    recordData: { V_LBTEST: "POTASSIUM", V_LBORRES: 4.1, V_LBORRESU: "mmol/L", V_LBNRIND: "NORMAL" }
                },
                {
                    recordId: 633,
                    recordOid: "REC-633",
                    studyKey: "STUDY",
                    subjectId: 203,
                    subjectOid: "SUBJ-203",
                    subjectKey: "SUB3",
                    siteId: 102,
                    formId: 304,
                    formKey: "F_LB",
                    intervalId: 502,
                    visitId: 402,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-12T15:00:00Z",
                    dateModified: "2026-01-12T15:15:00Z",
                    lastUpdated: "2026-01-12T15:15:00Z",
                    keywords: [],
                    recordData: { V_LBTEST: "ALT", V_LBORRES: 32.0, V_LBORRESU: "U/L", V_LBNRIND: "NORMAL" }
                },
                {
                    recordId: 634,
                    recordOid: "REC-634",
                    studyKey: "STUDY",
                    subjectId: 204,
                    subjectOid: "SUBJ-204",
                    subjectKey: "SUB4",
                    siteId: 102,
                    formId: 304,
                    formKey: "F_LB",
                    intervalId: 501,
                    visitId: 401,
                    parentRecordId: null,
                    recordType: "Standard",
                    recordStatus: "Verified",
                    deleted: false,
                    dateCreated: "2026-01-13T09:10:00Z",
                    dateModified: "2026-01-13T09:30:00Z",
                    lastUpdated: "2026-01-13T09:30:00Z",
                    keywords: [],
                    recordData: { V_LBTEST: "CREATININE", V_LBORRES: 1.05, V_LBORRESU: "mg/dL", V_LBNRIND: "NORMAL" }
                }
            ]
        },
        queries: [
            {
                studyKey: "STUDY",
                subjectId: 201,
                annotationId: 701,
                description: "Please verify demographic details.",
                recordId: 601,
                variable: "V_AGE",
                subjectKey: "SUB1",
                dateCreated: "2026-01-12T10:00:00Z",
                dateModified: "2026-01-12T10:00:00Z",
                annotationType: "subject",
                subjectOid: "SUBJ-201",
                type: "Query",
                lastUpdated: "2026-01-12T10:00:00Z",
                queryComments: [
                    {
                        sequence: 1,
                        annotationStatus: "Monitor Open",
                        user: "sim_monitor",
                        comment: "Please verify demographic details.",
                        closed: false,
                        date: "2026-01-12T10:00:00Z"
                    }
                ]
            },
            {
                studyKey: "STUDY",
                subjectId: 201,
                annotationId: 702,
                description: "Check vital sign measurement.",
                recordId: 602,
                variable: "V_WEIGHT",
                subjectKey: "SUB1",
                dateCreated: "2026-01-12T10:00:00Z",
                dateModified: "2026-01-12T10:00:00Z",
                annotationType: "record",
                subjectOid: "SUBJ-201",
                type: "Query",
                lastUpdated: "2026-01-12T10:00:00Z",
                queryComments: [
                    {
                        sequence: 1,
                        annotationStatus: "Monitor Open",
                        user: "sim_monitor",
                        comment: "Check vital sign measurement.",
                        closed: false,
                        date: "2026-01-12T10:00:00Z"
                    }
                ]
            },
            {
                studyKey: "STUDY",
                subjectId: 202,
                annotationId: 703,
                description: "Repeat systolic reading confirmed after 10-minute rest.",
                recordId: 603,
                variable: "V_SYSBP",
                subjectKey: "SUB2",
                dateCreated: "2026-01-14T11:00:00Z",
                dateModified: "2026-01-14T11:30:00Z",
                annotationType: "record",
                subjectOid: "SUBJ-202",
                type: "Query",
                lastUpdated: "2026-01-14T11:30:00Z",
                queryComments: [
                    {
                        sequence: 1,
                        annotationStatus: "Subject Answered",
                        user: "sim_coordinator",
                        comment: "Repeat systolic reading confirmed after 10-minute rest.",
                        closed: false,
                        date: "2026-01-14T11:30:00Z"
                    }
                ]
            },
            {
                studyKey: "STUDY",
                subjectId: 203,
                annotationId: 704,
                description: "Confirmed unit notation matches study data dictionary.",
                recordId: 604,
                variable: "V_PULSE",
                subjectKey: "SUB3",
                dateCreated: "2026-01-15T16:20:00Z",
                dateModified: "2026-01-15T16:45:00Z",
                annotationType: "record",
                subjectOid: "SUBJ-203",
                type: "Query",
                lastUpdated: "2026-01-15T16:45:00Z",
                queryComments: [
                    {
                        sequence: 1,
                        annotationStatus: "Monitor Closed",
                        user: "sim_monitor",
                        comment: "Confirmed unit notation matches study data dictionary.",
                        closed: true,
                        date: "2026-01-15T16:45:00Z"
                    }
                ]
            }
        ],
        audits: [
            {
                recordRevisionId: 1201,
                studyKey: "STUDY",
                recordId: 601,
                recordOid: "REC-601",
                recordRevision: 1,
                dataRevision: 1,
                recordStatus: "Complete",
                subjectId: 201,
                subjectOid: "SUBJ-201",
                subjectKey: "SUB1",
                siteId: 101,
                formKey: "F_DM",
                intervalId: 501,
                role: "Investigator",
                user: "sim_user",
                reasonForChange: "Initial Demographics Record capture",
                deleted: false,
                dateCreated: "2026-01-10T09:30:00Z",
                lastUpdated: "2026-01-10T09:30:00Z"
            },
            {
                recordRevisionId: 1202,
                studyKey: "STUDY",
                recordId: 601,
                recordOid: "REC-601",
                recordRevision: 2,
                dataRevision: 2,
                recordStatus: "Complete",
                subjectId: 201,
                subjectOid: "SUBJ-201",
                subjectKey: "SUB1",
                siteId: 101,
                formKey: "F_DM",
                intervalId: 501,
                role: "Clinical Data Manager",
                user: "sim_cdm",
                reasonForChange: "Updated age Variable after Query review",
                deleted: false,
                dateCreated: "2026-01-12T10:15:00Z",
                lastUpdated: "2026-01-12T10:15:00Z"
            },
            {
                recordRevisionId: 1203,
                studyKey: "STUDY",
                recordId: 601,
                recordOid: "REC-601",
                recordRevision: 3,
                dataRevision: 2,
                recordStatus: "Verified",
                subjectId: 201,
                subjectOid: "SUBJ-201",
                subjectKey: "SUB1",
                siteId: 101,
                formKey: "F_DM",
                intervalId: 501,
                role: "Clinical Monitor",
                user: "sim_monitor",
                reasonForChange: "Source data verification completed",
                deleted: false,
                dateCreated: "2026-01-13T14:20:00Z",
                lastUpdated: "2026-01-13T14:20:00Z"
            },
            {
                recordRevisionId: 1204,
                studyKey: "STUDY",
                recordId: 601,
                recordOid: "REC-601",
                recordRevision: 4,
                dataRevision: 2,
                recordStatus: "Signed",
                subjectId: 201,
                subjectOid: "SUBJ-201",
                subjectKey: "SUB1",
                siteId: 101,
                formKey: "F_DM",
                intervalId: 501,
                role: "Principal Investigator",
                user: "sim_pi",
                reasonForChange: "21 CFR Part 11 electronic signature sign-off",
                deleted: false,
                dateCreated: "2026-01-15T18:35:45Z",
                lastUpdated: "2026-01-15T18:35:45Z"
            }
        ],
        vpat: [
            {
                criteria: "Principle 1: Perceivable",
                standard: "WCAG 2.1 Level AA",
                status: "PASS",
                wcagCompliance: "PASS",
                notes: "Unofficial open-source imednet-toolkit portal & TUI: Furo tokens (>= 4.5:1 AA, >= 7:1 prefers-contrast: more), forced-colors support, titled Mermaid SVGs, and tabular fallbacks"
            },
            {
                criteria: "Principle 2: Operable",
                standard: "WCAG 2.1 Level AA",
                status: "PASS",
                wcagCompliance: "PASS",
                notes: "Roving tabindex tablists (Arrow, Home, End), visible 2px focus-visible rings, keyboard-scrollable code/diagram regions, and full keyboard TUI bindings"
            },
            {
                criteria: "Principle 3: Understandable",
                standard: "WCAG 2.1 Level AA",
                status: "PASS",
                wcagCompliance: "PASS",
                notes: "SC 2.5.3 Label-in-Name control labels, polite ARIA live simulation preview status announcements, and clear CLI/TUI error diagnostics"
            },
            {
                criteria: "Principle 4: Robust",
                standard: "WCAG 2.1 Level AA",
                status: "PASS",
                wcagCompliance: "PASS",
                notes: "Community-maintained open-source SDK (not affiliated with Mednet Solutions); verified in CI via Chromium Playwright — report issues at https://github.com/fderuiter/imednet-toolkit/issues"
            }
        ]
    };

    // -------------------------------------------------------------------------
    // Verified read-only scenario snippets (offline simulation mode)
    // -------------------------------------------------------------------------
    const SNIPPETS = {
        sdk: {
            records: `# Query Vital Signs records and export to pandas DataFrame\nfrom imednet import ImednetSDK\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    records = list(sdk.records.list(study_key="STUDY", form_key="F_VS"))\n    df = sdk.records.to_dataframe(\n        study_key="STUDY",\n        form_key="F_VS",\n        flatten=True,\n    )\n    print(df.head())`,
            studies: `# List available clinical studies\nfrom imednet import ImednetSDK\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    studies = list(sdk.studies.list())\n    for s in studies:\n        print(f"{s.study_key}: {s.study_name} ({s.study_type})")`,
            forms: `# List study forms and metadata\nfrom imednet import ImednetSDK\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    forms = list(sdk.forms.list(study_key="STUDY"))\n    for f in forms:\n        print(f"{f.form_name} ({f.form_key})")`,
            variables: `# List study variables and inspect metadata\nfrom imednet import ImednetSDK\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    variables = list(sdk.variables.list(study_key="STUDY"))\n    for v in variables[:5]:\n        print(f"{v.variable_name} ({v.variable_type}) on {v.form_key}")`,
            queries: `# Inspect open study queries by variable\nfrom imednet import ImednetSDK\nfrom imednet.models.queries import QueryStatus\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    queries = [\n        q for q in sdk.queries.list(study_key="STUDY")\n        if q.status == QueryStatus.OPEN\n    ]\n    print(f"Open queries: {len(queries)}")`,
            datadict: `# Extract and validate the canonical Study Data Dictionary\nfrom imednet import ImednetSDK\nfrom imednet.datadict import load_from_api, validate\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    datadict = load_from_api(sdk, "STUDY")\n    issues = validate(datadict)\n    form = next((f for f in datadict.forms if f.formKey == "F_VS"), None)\n    if form is not None:\n        print(f"{form.formKey}: {len(form.variables)} variables, {len(issues)} issues")`,
            audit: `# Verify 21 CFR Part 11 RecordRevision chain integrity\nfrom imednet import ImednetSDK\nfrom imednet.models.record_revisions import RecordRevision\n\nwith ImednetSDK(simulation_mode=True) as sdk:\n    audit = list(sdk.record_revisions.list(study_key="STUDY", record_id=601))\n    validated_chain = RecordRevision.validate_chain(audit)\n    print(f"Verified {len(validated_chain)} revisions for REC-601")`,
            vpat: `# Verify WCAG 2.1 Level AA conformance declarations in docs/reference/VPAT.rst\nfrom pathlib import Path\n\nvpat_text = Path("docs/reference/VPAT.rst").read_text(encoding="utf-8")\nprinciples = [\n    line.strip()\n    for line in vpat_text.splitlines()\n    if "Supports (WCAG 2.1 Level AA)" in line\n]\nassert len(principles) == 4\nprint(f"Verified {len(principles)} WCAG 2.1 Level AA principles in VPAT.rst")`
        },
        rest: {
            records: `GET /api/v1/edc/studies/STUDY/records?filter=formKey==F_VS&size=10 HTTP/1.1\nHost: edc.prod.imednetapi.com\nx-api-key: <API_KEY>\nx-imn-security-key: <SECURITY_KEY>\nAccept: application/json`,
            studies: `GET /api/v1/edc/studies HTTP/1.1\nHost: edc.prod.imednetapi.com\nx-api-key: <API_KEY>\nx-imn-security-key: <SECURITY_KEY>\nAccept: application/json`,
            forms: `GET /api/v1/edc/studies/STUDY/forms HTTP/1.1\nHost: edc.prod.imednetapi.com\nx-api-key: <API_KEY>\nx-imn-security-key: <SECURITY_KEY>\nAccept: application/json`,
            variables: `GET /api/v1/edc/studies/STUDY/variables HTTP/1.1\nHost: edc.prod.imednetapi.com\nx-api-key: <API_KEY>\nx-imn-security-key: <SECURITY_KEY>\nAccept: application/json`,
            queries: `GET /api/v1/edc/studies/STUDY/queries HTTP/1.1\nHost: edc.prod.imednetapi.com\nx-api-key: <API_KEY>\nx-imn-security-key: <SECURITY_KEY>\nAccept: application/json`
        },
        cli: {
            datadict: `# Extract canonical Study Data Dictionary and validate schema rules\nimednet datadict from-api STUDY --simulation --output study_datadict.json\nimednet datadict validate study_datadict.json --format json`,
            part11: `# Inspect 21 CFR Part 11 RecordRevision audit trail for REC-601\nimednet record-revisions list STUDY --simulation --filter "recordId==601" --format json`,
            vpat: `# Run automated WCAG 2.1 Level AA portal conformance verification\npytest tests/unit/test_docs_accessibility.py -q`
        }
    };

    // -------------------------------------------------------------------------
    // Helper: Evaluate QueryStatus.OPEN from nested queryComments
    // -------------------------------------------------------------------------
    const QUERY_CLAUSE_SPLIT_RE = /[,;|/()]|\bbut\b/;
    const QUERY_WORD_TOKEN_RE = /[a-z0-9']+/g;
    const QUERY_NEGATION_RE = /^(?:not|no|non|un|never|without|neither|nor|cannot|.*n't)$/;
    const QUERY_ANSWER_TOKEN_RE = /^(?:re)?answer(?:s|ed|ing)?$/;
    const QUERY_CANCEL_TOKEN_RE = /^(?:re)?cancel(?:s|ed|led|ing|ling|lation)?$/;
    const QUERY_CLOSE_TOKEN_RE = /^(?:re)?(?:close|closes|closed|closing|closure)$/;

    function hasNonNegatedQueryToken(text, pattern) {
        if (!text) return false;
        const clauses = String(text).toLowerCase().split(QUERY_CLAUSE_SPLIT_RE);
        for (let cIdx = 0; cIdx < clauses.length; cIdx++) {
            const tokens = clauses[cIdx].match(QUERY_WORD_TOKEN_RE) || [];
            for (let tIdx = 0; tIdx < tokens.length; tIdx++) {
                if (pattern.test(tokens[tIdx])) {
                    const lookback = tokens.slice(Math.max(0, tIdx - 3), tIdx);
                    const isNegated = lookback.some(function (prev) {
                        return QUERY_NEGATION_RE.test(prev);
                    });
                    if (!isNegated) return true;
                }
            }
        }
        return false;
    }

    function isOpenQuery(queryItem) {
        if (!queryItem || typeof queryItem !== "object") return false;
        if (typeof queryItem.status === "string" && queryItem.status.trim() !== "") {
            return queryItem.status.trim().toUpperCase() === "OPEN";
        }
        const comments = Array.isArray(queryItem.queryComments) ? queryItem.queryComments : [];
        if (comments.length === 0) return true;

        let latestComment = comments[0];
        let latestSeq = Number.isInteger(Number(latestComment && latestComment.sequence))
            ? parseInt(latestComment.sequence, 10)
            : -1;
        if (Number.isNaN(latestSeq)) latestSeq = -1;
        let latestIdx = 0;

        for (let idx = 1; idx < comments.length; idx++) {
            const commentObj = comments[idx];
            const parsedSeq =
                commentObj && commentObj.sequence !== null && commentObj.sequence !== undefined
                    ? parseInt(commentObj.sequence, 10)
                    : -1;
            const seq = Number.isNaN(parsedSeq) ? -1 : parsedSeq;
            if (seq > latestSeq || (seq === latestSeq && idx > latestIdx)) {
                latestComment = commentObj;
                latestSeq = seq;
                latestIdx = idx;
            }
        }

        if (!latestComment || typeof latestComment !== "object") return true;
        const rawClosed = latestComment.closed;
        let isClosed = null;
        if (typeof rawClosed === "boolean") {
            isClosed = rawClosed;
        } else if (typeof rawClosed === "string") {
            const normalizedClosed = rawClosed.trim().toLowerCase();
            if (normalizedClosed === "true" || normalizedClosed === "false") {
                isClosed = normalizedClosed === "true";
            }
        }

        const rawStatus =
            latestComment.annotation_status !== undefined && latestComment.annotation_status !== null
                ? latestComment.annotation_status
                : latestComment.annotationStatus;
        const statusText = rawStatus ? String(rawStatus).trim() : "";

        if (isClosed === false) {
            return !hasNonNegatedQueryToken(statusText, QUERY_ANSWER_TOKEN_RE);
        }
        if (isClosed === true) {
            return false;
        }
        if (hasNonNegatedQueryToken(statusText, QUERY_CANCEL_TOKEN_RE)) return false;
        if (hasNonNegatedQueryToken(statusText, QUERY_ANSWER_TOKEN_RE)) return false;
        if (hasNonNegatedQueryToken(statusText, QUERY_CLOSE_TOKEN_RE)) return false;
        return true;
    }

    // -------------------------------------------------------------------------
    // Helper: Escape HTML
    // -------------------------------------------------------------------------
    function escapeHtml(str) {
        if (str === null || str === undefined) return "";
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    // -------------------------------------------------------------------------
    // Helper: Copy text safely with button status reset and polite ARIA status
    // -------------------------------------------------------------------------
    function rememberBaselineBadge(badge, message) {
        if (!badge) return;
        if (badge._copyResetTimer) {
            globalThis.clearTimeout(badge._copyResetTimer);
            badge._copyResetTimer = null;
        }
        if (badge.classList && typeof badge.classList.remove === "function") {
            badge.classList.remove("explorer-metric-badge--danger");
        }
        badge._baselineText = message;
    }

    function bindCopyButton(btn, getText, defaultLabel, statusBadge) {
        if (!btn) return;

        function announceCopyStatus(message, isDanger) {
            if (!statusBadge) {
                return;
            }
            if (!statusBadge._copyResetTimer && statusBadge._baselineText === undefined) {
                statusBadge._baselineText = statusBadge.textContent;
            }
            if (statusBadge._copyResetTimer) {
                globalThis.clearTimeout(statusBadge._copyResetTimer);
            }
            statusBadge.textContent = message;
            if (statusBadge.classList && typeof statusBadge.classList.toggle === "function") {
                statusBadge.classList.toggle("explorer-metric-badge--danger", Boolean(isDanger));
            }
            statusBadge._copyResetTimer = globalThis.setTimeout(function () {
                if (statusBadge.classList && typeof statusBadge.classList.remove === "function") {
                    statusBadge.classList.remove("explorer-metric-badge--danger");
                }
                if (statusBadge._baselineText !== undefined) {
                    statusBadge.textContent = statusBadge._baselineText;
                }
                statusBadge._copyResetTimer = null;
            }, 1500);
        }

        const onSuccess = function () {
            announceCopyStatus(defaultLabel + " succeeded — Copied to clipboard.", false);
        };
        const onFailure = function () {
            announceCopyStatus(
                defaultLabel +
                    " failed — Clipboard unavailable; select and copy text manually.",
                true
            );
        };

        if (typeof globalThis.__imednetBindCopyButton === "function") {
            globalThis.__imednetBindCopyButton(btn, {
                getText: getText,
                defaultLabel: defaultLabel,
                resetDelayMs: 1500,
                onSuccess: onSuccess,
                onFailure: onFailure
            });
            return;
        }

        // Graceful fallback if showcase.js is executed standalone without code_blocks.js
        const baselineText = defaultLabel || (btn.textContent || "").trim() || "Copy";
        const hasBaselineAria =
            typeof btn.hasAttribute === "function"
                ? btn.hasAttribute("aria-label")
                : Boolean(btn.getAttribute && btn.getAttribute("aria-label"));
        const baselineAria =
            hasBaselineAria && typeof btn.getAttribute === "function"
                ? btn.getAttribute("aria-label") || ""
                : "";

        function setFallbackState(tempLabel) {
            btn.textContent = tempLabel;
            if (hasBaselineAria && baselineAria && typeof btn.setAttribute === "function") {
                btn.setAttribute("aria-label", tempLabel + " - " + baselineAria);
            }
            if (btn._copyResetTimer) {
                globalThis.clearTimeout(btn._copyResetTimer);
            }
            btn._copyResetTimer = globalThis.setTimeout(function () {
                btn.textContent = baselineText;
                if (hasBaselineAria && typeof btn.setAttribute === "function") {
                    btn.setAttribute("aria-label", baselineAria);
                }
                btn._copyResetTimer = null;
            }, 1500);
        }

        function copyTextWithExecCommand(text) {
            if (
                typeof document === "undefined" ||
                typeof document.createElement !== "function" ||
                typeof document.execCommand !== "function" ||
                !document.body ||
                typeof document.body.appendChild !== "function"
            ) {
                return false;
            }
            const helper = document.createElement("textarea");
            helper.value = text;
            if (typeof helper.setAttribute === "function") {
                helper.setAttribute("readonly", "");
            }
            if (helper.style) {
                helper.style.position = "fixed";
                helper.style.opacity = "0";
                helper.style.pointerEvents = "none";
            }
            document.body.appendChild(helper);
            try {
                if (typeof helper.select === "function") {
                    helper.select();
                }
                return Boolean(document.execCommand("copy"));
            } catch (_execErr) {
                return false;
            } finally {
                if (typeof helper.remove === "function") {
                    helper.remove();
                } else if (helper.parentNode && typeof helper.parentNode.removeChild === "function") {
                    helper.parentNode.removeChild(helper);
                }
            }
        }

        btn.addEventListener("click", function () {
            const text = typeof getText === "function" ? getText() : "";
            if (
                typeof navigator === "undefined" ||
                !navigator.clipboard ||
                typeof navigator.clipboard.writeText !== "function"
            ) {
                if (copyTextWithExecCommand(text)) {
                    setFallbackState("Copied!");
                    onSuccess();
                } else {
                    setFallbackState("Copy failed");
                    onFailure();
                }
                return;
            }
            try {
                Promise.resolve(navigator.clipboard.writeText(text)).then(
                    function () {
                        setFallbackState("Copied!");
                        onSuccess();
                    },
                    function () {
                        setFallbackState("Copy failed");
                        onFailure();
                    }
                );
            } catch (_err) {
                setFallbackState("Copy failed");
                onFailure();
            }
        });
    }

    // -------------------------------------------------------------------------
    // Helper: Render Tabular DataFrame view
    // -------------------------------------------------------------------------
    function renderDataFrameTable(items, captionText) {
        if (!items || !items.length) {
            return `<div class="explorer-empty-state">No records found.</div>`;
        }

        const keys = Object.keys(items[0]);
        let html = `<div class="explorer-table-wrapper" tabindex="0" role="region" aria-label="${escapeHtml(captionText)}">`;
        html += `<table class="explorer-dataframe-table">`;
        if (captionText) {
            html += `<caption>${escapeHtml(captionText)} — ${items.length} items</caption>`;
        }
        html += `<thead><tr>`;
        html += `<th scope="col" class="index-cell">#</th>`;
        keys.forEach(function (k) {
            html += `<th scope="col">${escapeHtml(k)}</th>`;
        });
        html += `</tr></thead><tbody>`;

        items.forEach(function (record, index) {
            html += `<tr>`;
            html += `<td class="index-cell">${index}</td>`;
            keys.forEach(function (k) {
                const val = record[k];
                let cellHtml = escapeHtml(val);
                if (k === "queryComments" && Array.isArray(val)) {
                    const latest = val.length ? val[val.length - 1] : null;
                    const statusLabel = latest && latest.annotationStatus ? String(latest.annotationStatus) : "Open";
                    const lowerStatus = statusLabel.toLowerCase();
                    const commentBadge = lowerStatus.includes("closed")
                        ? "badge-success"
                        : lowerStatus.includes("open") || lowerStatus.includes("answered")
                        ? "badge-warning"
                        : "badge-neutral";
                    cellHtml = `<span class="status-badge ${commentBadge}">${escapeHtml(statusLabel)}</span> <code>(${val.length})</code>`;
                } else if (k === "STATUS" || k === "status" || k === "recordStatus" || k === "wcagCompliance") {
                    const lowerVal = String(val).toLowerCase();
                    const badgeClass = lowerVal.includes("verified") || lowerVal.includes("signed") || lowerVal.includes("pass") || lowerVal.includes("complete") || lowerVal.includes("locked")
                        ? "badge-success"
                        : lowerVal.includes("open") || lowerVal.includes("answered")
                        ? "badge-warning"
                        : "badge-neutral";
                    cellHtml = `<span class="status-badge ${badgeClass}">${cellHtml}</span>`;
                } else if (typeof val === "boolean") {
                    cellHtml = val ? `<span class="status-badge badge-success">true</span>` : `<span class="status-badge badge-neutral">false</span>`;
                } else if (val !== null && typeof val === "object") {
                    cellHtml = `<code>${escapeHtml(JSON.stringify(val))}</code>`;
                }
                html += `<td>${cellHtml}</td>`;
            });
            html += `</tr>`;
        });

        html += `</tbody></table></div>`;
        return html;
    }

    // -------------------------------------------------------------------------
    // Helper: Render Form Variable Structure
    // -------------------------------------------------------------------------
    function renderCrfStructure(formDef) {
        if (!formDef) return "";
        const rules = Array.isArray(formDef.businessLogic) ? formDef.businessLogic : [];
        let html = `<div class="crf-view-container">`;
        html += `<div class="crf-header">`;
        html += `<h4><span class="crf-tag">${escapeHtml(formDef.formType || "Standard")}</span> ${escapeHtml(formDef.formName)} <span class="crf-oid">(${escapeHtml(formDef.formKey || formDef.formId)} &middot; ID ${escapeHtml(formDef.formId)})</span></h4>`;
        html += `<p class="crf-desc">Canonical Data Dictionary Form schema (${formDef.variables.length} Variables, ${rules.length} BusinessLogicRules)</p>`;
        html += `</div>`;

        html += `<div class="form-variables-grid">`;
        formDef.variables.forEach(function (variable) {
            const reqText = String(variable.required || "").toLowerCase();
            const isRequired = variable.required === true || reqText === "yes" || reqText === "auto query";
            let constraintLabel = "Sequence";
            let constraintVal = String(variable.sequence || "");
            if (Array.isArray(variable.choices) && variable.choices.length) {
                constraintLabel = "Choices";
                constraintVal = variable.choices.map(function (c) { return c.choiceValue; }).join(", ");
            } else if (variable.format) {
                constraintLabel = "Format";
                constraintVal = variable.format;
            } else if (variable.precision !== null && variable.precision !== undefined) {
                constraintLabel = "Precision";
                constraintVal = variable.precision;
            }

            html += `<div class="form-variable-card">`;
            html += `<div class="form-variable-header">`;
            html += `<span class="form-variable-id">${escapeHtml(variable.variableName)}</span>`;
            if (isRequired) {
                html += `<span class="crf-badge-required">Required</span>`;
            } else {
                html += `<span class="crf-badge-optional">Optional</span>`;
            }
            html += `</div>`;
            html += `<div class="form-variable-label">${escapeHtml(variable.label)}</div>`;
            html += `<div class="form-variable-meta">`;
            html += `<span class="crf-meta-item"><strong>Type:</strong> <code>${escapeHtml(variable.variableType)}</code></span>`;
            html += `<span class="crf-meta-item"><strong>${constraintLabel}:</strong> <code>${escapeHtml(constraintVal)}</code></span>`;
            html += `</div>`;
            html += `</div>`;
        });
        html += `</div>`;

        if (rules.length) {
            html += `<div class="crf-rules-section">`;
            html += `<h5 class="crf-rules-heading">BusinessLogicRule Definitions</h5>`;
            html += `<div class="form-variables-grid">`;
            rules.forEach(function (rule) {
                html += `<div class="form-variable-card">`;
                html += `<div class="form-variable-header">`;
                html += `<span class="form-variable-id">${escapeHtml(rule.id)}</span>`;
                html += `<span class="status-badge badge-success">${escapeHtml(rule.status || "Active")}</span>`;
                html += `</div>`;
                html += `<div class="form-variable-label">${escapeHtml(rule.name)}</div>`;
                html += `<div class="form-variable-meta">`;
                html += `<span class="crf-meta-item"><strong>Category:</strong> <code>${escapeHtml(rule.type)}</code></span>`;
                html += `<span class="crf-meta-item"><strong>Form:</strong> <code>${escapeHtml(rule.form)}</code></span>`;
                html += `</div>`;
                html += `</div>`;
            });
            html += `</div></div>`;
        }

        html += `</div>`;
        return html;
    }

    // -------------------------------------------------------------------------
    // Delegate overflowing code-block focus checks to shared code_blocks.js helper
    // -------------------------------------------------------------------------
    function scheduleCheckCodeBlocks() {
        if (typeof globalThis.__imednetScheduleCheckCodeBlocks === "function") {
            globalThis.__imednetScheduleCheckCodeBlocks();
        } else if (typeof globalThis.imednetScheduleCheckCodeBlocks === "function") {
            globalThis.imednetScheduleCheckCodeBlocks();
        }
    }

    // -------------------------------------------------------------------------
    // Shared WAI-ARIA Tablist Binder (ArrowRight/Left/Down/Up, Home, End + roving tabindex)
    // -------------------------------------------------------------------------
    function syncTablistRovingTabindex(tabs) {
        const tabArray = Array.from(tabs || []).filter(Boolean);
        if (!tabArray.length) return;
        let hasSelected = false;
        tabArray.forEach(function (tab) {
            const selected = tab.getAttribute("aria-selected") === "true";
            if (selected) hasSelected = true;
            tab.setAttribute("tabindex", selected ? "0" : "-1");
        });
        if (!hasSelected) {
            tabArray[0].setAttribute("tabindex", "0");
        }
    }

    function bindTablist(tabs, onActivate) {
        const tabArray = Array.from(tabs || []).filter(Boolean);
        if (!tabArray.length) return;
        syncTablistRovingTabindex(tabArray);

        tabArray.forEach(function (tab, index) {
            tab.addEventListener("click", function () {
                onActivate(tab, index);
                syncTablistRovingTabindex(tabArray);
            });

            tab.addEventListener("keydown", function (e) {
                let targetIndex = null;
                if (e.key === "ArrowRight" || e.key === "ArrowDown") {
                    targetIndex = (index + 1) % tabArray.length;
                } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
                    targetIndex = (index - 1 + tabArray.length) % tabArray.length;
                } else if (e.key === "Home") {
                    targetIndex = 0;
                } else if (e.key === "End") {
                    targetIndex = tabArray.length - 1;
                }

                if (targetIndex !== null) {
                    e.preventDefault();
                    const nextTab = tabArray[targetIndex];
                    onActivate(nextTab, targetIndex);
                    syncTablistRovingTabindex(tabArray);
                    if (typeof nextTab.focus === "function") {
                        nextTab.focus();
                    }
                }
            });
        });
    }

    // -------------------------------------------------------------------------
    // Main Initialization
    // -------------------------------------------------------------------------
    function initExplorer() {
        const root = document.getElementById("interactive-showcase-root");
        if (!root) return; // Not on page or already initialized

        // Persona tab switching
        const personaTabs = root.querySelectorAll(".showcase-persona-tab");
        const personaPanels = root.querySelectorAll(".showcase-panel");

        function isValidPanel(targetId) {
            if (!targetId) return false;
            for (let i = 0; i < personaPanels.length; i++) {
                if (personaPanels[i].id === targetId) return true;
            }
            return false;
        }

        function switchPersona(targetId, updateHistory) {
            if (updateHistory === undefined) {
                updateHistory = true;
            }
            const activeId = isValidPanel(targetId) ? targetId : "panel-integration";

            personaTabs.forEach(function (tab) {
                const isActive = tab.getAttribute("data-target") === activeId;
                tab.setAttribute("aria-selected", isActive ? "true" : "false");
                tab.setAttribute("tabindex", isActive ? "0" : "-1");
                tab.classList.toggle("active", isActive);
            });

            personaPanels.forEach(function (panel) {
                const isMatch = panel.id === activeId;
                panel.classList.toggle("active", isMatch);
                if (isMatch) {
                    panel.removeAttribute("hidden");
                } else {
                    panel.setAttribute("hidden", "true");
                }
            });

            if (updateHistory && window.history && typeof window.history.replaceState === "function") {
                window.history.replaceState(null, "", "#" + activeId);
            }

            scheduleCheckCodeBlocks();
        }

        function getHashTarget() {
            if (!window.location.hash) return null;
            return window.location.hash.replace(/^#/, "");
        }

        // Initialize persona from URL hash (safely falling back to default panel-integration)
        const initialHash = getHashTarget();
        if (initialHash && isValidPanel(initialHash)) {
            switchPersona(initialHash, false);
            const targetEl = document.getElementById(initialHash);
            if (targetEl && typeof targetEl.scrollIntoView === "function") {
                targetEl.scrollIntoView();
            }
        } else {
            switchPersona("panel-integration", false);
        }

        window.addEventListener("hashchange", function () {
            const currentHash = getHashTarget();
            if (isValidPanel(currentHash)) {
                switchPersona(currentHash, false);
            }
        });

        bindTablist(personaTabs, function (tab) {
            const targetId = tab.getAttribute("data-target");
            switchPersona(targetId);
        });

        // External triggers (e.g. from role cards at top of portal)
        document.querySelectorAll("[data-persona-target]").forEach(function (trigger) {
            trigger.addEventListener("click", function (e) {
                e.preventDefault();
                const target = trigger.getAttribute("data-persona-target");
                switchPersona(target);
                const mql =
                    typeof globalThis.matchMedia === "function"
                        ? globalThis.matchMedia("(prefers-reduced-motion: reduce)")
                        : null;
                const prefersReducedMotion = Boolean(mql && mql.matches);
                const el = document.getElementById("interactive-showcase-root");
                if (el && typeof el.scrollIntoView === "function") {
                    el.scrollIntoView({
                        behavior: prefersReducedMotion ? "auto" : "smooth",
                        block: "start"
                    });
                }
                const activeId = isValidPanel(target) ? target : "panel-integration";
                let activeTab = null;
                personaTabs.forEach(function (tab) {
                    if (tab.getAttribute("data-target") === activeId) {
                        activeTab = tab;
                    }
                });
                if (activeTab && typeof activeTab.focus === "function") {
                    activeTab.focus({ preventScroll: true });
                }
            });
        });

        // ---------------------------------------------------------------------
        // 1. Integration Engineer Panel (Read-Only Scenario Explorer)
        // ---------------------------------------------------------------------
        const ieSelectDataset = root.querySelector("#ie-dataset-select");
        const ieModeSdk = root.querySelector("#ie-mode-sdk");
        const ieModeRest = root.querySelector("#ie-mode-rest");
        const ieCodeDisplay = root.querySelector("#ie-code-display");
        const ieSnippetCopyBtn = root.querySelector("#ie-snippet-copy-btn");
        const ieMetricBadge = root.querySelector("#ie-metric-badge");
        const ieOutputTabTable = root.querySelector("#ie-tab-table");
        const ieOutputTabJson = root.querySelector("#ie-tab-json");
        const ieViewTable = root.querySelector("#ie-view-table");
        const ieViewJson = root.querySelector("#ie-view-json");
        const ieJsonPre = root.querySelector("#ie-json-pre code");
        const ieCopyBtn = root.querySelector("#ie-copy-btn");

        let currentIeMode = "sdk";

        function updateIeSnippet() {
            if (!ieSelectDataset || !ieCodeDisplay) return;
            const ds = ieSelectDataset.value;
            const snippet = SNIPPETS[currentIeMode][ds] || "";
            ieCodeDisplay.textContent = snippet;
            ieCodeDisplay.className = currentIeMode === "sdk" ? "language-python" : "language-http";
            scheduleCheckCodeBlocks();
        }

        function flattenRecordForDataFrame(rec) {
            if (!rec || typeof rec !== "object") return rec;
            const flat = {
                recordId: rec.recordId,
                studyKey: rec.studyKey,
                subjectKey: rec.subjectKey,
                formKey: rec.formKey,
                visitId: rec.visitId
            };
            if (rec.recordData && typeof rec.recordData === "object") {
                Object.keys(rec.recordData).forEach(function (varKey) {
                    flat[varKey] = rec.recordData[varKey];
                });
            }
            flat.recordStatus = rec.recordStatus;
            return flat;
        }

        function buildRestEnvelope(path, items, pageSize) {
            const size = pageSize || 25;
            const list = Array.isArray(items) ? items : [];
            const totalElements = list.length;
            const totalPages = totalElements > 0 ? Math.ceil(totalElements / size) : 0;
            return {
                metadata: {
                    status: "OK",
                    method: "GET",
                    path: path,
                    timestamp: "2026-01-15T17:00:00Z",
                    error: {}
                },
                pagination: {
                    currentPage: 0,
                    size: size,
                    totalPages: totalPages,
                    totalElements: totalElements,
                    sort: []
                },
                data: list.slice(0, size)
            };
        }

        function executeIntegrationQuery() {
            const datasetKey = ieSelectDataset ? ieSelectDataset.value : "records";
            const isRest = currentIeMode === "rest";
            let tableData = [];
            let jsonPayload = [];
            let caption = "STUDY Records (Vital Signs Form)";

            if (datasetKey === "records") {
                if (isRest) {
                    const vsRecords = MOCK_DATA.records.VS;
                    tableData = vsRecords.slice(0, 10);
                    caption = "REST Response: /api/v1/edc/studies/STUDY/records?filter=formKey==F_VS";
                    jsonPayload = buildRestEnvelope(
                        "/api/v1/edc/studies/STUDY/records?filter=formKey==F_VS",
                        vsRecords,
                        10
                    );
                } else {
                    tableData = MOCK_DATA.records.VS.map(flattenRecordForDataFrame);
                    caption = "pandas.DataFrame: STUDY / F_VS (Vital Signs Records)";
                    jsonPayload = tableData;
                }
            } else if (datasetKey === "studies") {
                tableData = MOCK_DATA.studies;
                caption = "Clinical Studies Catalog";
                jsonPayload = isRest
                    ? buildRestEnvelope("/api/v1/edc/studies", tableData, 25)
                    : tableData;
            } else if (datasetKey === "forms") {
                tableData = MOCK_DATA.formsCatalog;
                caption = "Study Forms Catalog (STUDY)";
                jsonPayload = isRest
                    ? buildRestEnvelope("/api/v1/edc/studies/STUDY/forms", tableData, 25)
                    : tableData;
            } else if (datasetKey === "variables") {
                tableData = MOCK_DATA.variables;
                caption = "Study Variables Catalog (STUDY)";
                jsonPayload = isRest
                    ? buildRestEnvelope("/api/v1/edc/studies/STUDY/variables", tableData, 25)
                    : tableData;
            } else if (datasetKey === "queries") {
                if (isRest) {
                    tableData = MOCK_DATA.queries;
                    caption = "Study Queries Ledger (STUDY)";
                    jsonPayload = buildRestEnvelope(
                        "/api/v1/edc/studies/STUDY/queries",
                        tableData,
                        25
                    );
                } else {
                    tableData = MOCK_DATA.queries.filter(isOpenQuery);
                    caption = "Study Queries Ledger (STUDY)";
                    jsonPayload = tableData;
                }
            }

            if (ieMetricBadge) {
                const ieBadgeMsg = `Simulation Preview (Deterministic Fixture) — ${caption} (${tableData.length} items)`;
                rememberBaselineBadge(ieMetricBadge, ieBadgeMsg);
                ieMetricBadge.textContent = ieBadgeMsg;
                ieMetricBadge.classList.add("active");
            }

            if (ieViewTable) {
                ieViewTable.innerHTML = renderDataFrameTable(tableData, caption);
            }

            if (ieJsonPre) {
                ieJsonPre.textContent = JSON.stringify(jsonPayload, null, 2);
            }
            scheduleCheckCodeBlocks();
        }

        if (ieSelectDataset) {
            ieSelectDataset.addEventListener("change", function () {
                updateIeSnippet();
                executeIntegrationQuery();
            });
        }

        if (ieModeSdk && ieModeRest) {
            ieModeSdk.addEventListener("click", function () {
                currentIeMode = "sdk";
                ieModeSdk.classList.add("active");
                ieModeSdk.setAttribute("aria-pressed", "true");
                ieModeRest.classList.remove("active");
                ieModeRest.setAttribute("aria-pressed", "false");
                updateIeSnippet();
                executeIntegrationQuery();
            });
            ieModeRest.addEventListener("click", function () {
                currentIeMode = "rest";
                ieModeRest.classList.add("active");
                ieModeRest.setAttribute("aria-pressed", "true");
                ieModeSdk.classList.remove("active");
                ieModeSdk.setAttribute("aria-pressed", "false");
                updateIeSnippet();
                executeIntegrationQuery();
            });
        }

        bindCopyButton(ieSnippetCopyBtn, function () {
            return ieCodeDisplay ? ieCodeDisplay.textContent : "";
        }, "Copy Code", ieMetricBadge);

        // View toggle for IE
        function switchIeView(view) {
            if (view === "table") {
                ieOutputTabTable.classList.add("active");
                ieOutputTabTable.setAttribute("aria-selected", "true");
                ieOutputTabTable.setAttribute("tabindex", "0");
                ieOutputTabJson.classList.remove("active");
                ieOutputTabJson.setAttribute("aria-selected", "false");
                ieOutputTabJson.setAttribute("tabindex", "-1");
                ieViewTable.removeAttribute("hidden");
                ieViewJson.setAttribute("hidden", "true");
            } else {
                ieOutputTabJson.classList.add("active");
                ieOutputTabJson.setAttribute("aria-selected", "true");
                ieOutputTabJson.setAttribute("tabindex", "0");
                ieOutputTabTable.classList.remove("active");
                ieOutputTabTable.setAttribute("aria-selected", "false");
                ieOutputTabTable.setAttribute("tabindex", "-1");
                ieViewJson.removeAttribute("hidden");
                ieViewTable.setAttribute("hidden", "true");
            }
            scheduleCheckCodeBlocks();
        }

        if (ieOutputTabTable && ieOutputTabJson) {
            bindTablist([ieOutputTabTable, ieOutputTabJson], function (tab) {
                switchIeView(tab === ieOutputTabTable ? "table" : "json");
            });
        }

        bindCopyButton(ieCopyBtn, function () {
            return ieJsonPre ? ieJsonPre.textContent : "";
        }, "Copy JSON", ieMetricBadge);

        // ---------------------------------------------------------------------
        // 2. Clinical Data Manager Panel (Read-Only Scenario Explorer)
        // ---------------------------------------------------------------------
        const cdmSelectForm = root.querySelector("#cdm-form-select");
        const cdmModeSdk = root.querySelector("#cdm-mode-sdk");
        const cdmModeCli = root.querySelector("#cdm-mode-cli");
        const cdmSnippetTitle = root.querySelector("#cdm-snippet-title");
        const cdmCodeDisplay = root.querySelector("#cdm-code-display");
        const cdmSnippetCopyBtn = root.querySelector("#cdm-snippet-copy-btn");
        const cdmMetricBadge = root.querySelector("#cdm-metric-badge");
        const cdmOutputTabCrf = root.querySelector("#cdm-tab-crf");
        const cdmOutputTabJson = root.querySelector("#cdm-tab-json");
        const cdmViewCrf = root.querySelector("#cdm-view-crf");
        const cdmViewJson = root.querySelector("#cdm-view-json");
        const cdmJsonPre = root.querySelector("#cdm-json-pre code");
        const cdmCopyBtn = root.querySelector("#cdm-copy-btn");

        let currentCdmMode = "sdk";

        function updateCdmSnippet() {
            const formCode = cdmSelectForm ? cdmSelectForm.value : "VS";
            const formDef = MOCK_DATA.forms[formCode] || MOCK_DATA.forms.VS;
            const formKey = formDef.formKey || "F_VS";
            if (cdmSnippetTitle) {
                cdmSnippetTitle.textContent = `Read-Only Scenario Snippet (STUDY / ${formKey})`;
            }
            if (!cdmCodeDisplay) return;
            if (currentCdmMode === "sdk") {
                cdmCodeDisplay.textContent = SNIPPETS.sdk.datadict.replace('"F_VS"', `"${formKey}"`);
                cdmCodeDisplay.className = "language-python";
            } else {
                cdmCodeDisplay.textContent = SNIPPETS.cli.datadict;
                cdmCodeDisplay.className = "language-bash";
            }
            scheduleCheckCodeBlocks();
        }

        function executeCdmValidation() {
            const formKey = cdmSelectForm ? cdmSelectForm.value : "VS";
            const formDef = MOCK_DATA.forms[formKey] || MOCK_DATA.forms.VS;
            const ruleCount = Array.isArray(formDef.businessLogic) ? formDef.businessLogic.length : 0;
            const cdmBadgeMsg = `Simulation Preview (Deterministic Fixture) — ${formDef.formName} (${formDef.variables.length} Variables, ${ruleCount} BusinessLogicRules) | Reconciled with SimulationState`;

            if (cdmMetricBadge) {
                rememberBaselineBadge(cdmMetricBadge, cdmBadgeMsg);
                cdmMetricBadge.textContent = cdmBadgeMsg;
                cdmMetricBadge.classList.add("active");
            }

            if (cdmViewCrf) {
                cdmViewCrf.innerHTML = renderCrfStructure(formDef);
            }

            if (cdmJsonPre) {
                cdmJsonPre.textContent = JSON.stringify(formDef, null, 2);
            }
            scheduleCheckCodeBlocks();
        }

        if (cdmSelectForm) {
            cdmSelectForm.addEventListener("change", function () {
                updateCdmSnippet();
                executeCdmValidation();
            });
        }

        if (cdmModeSdk && cdmModeCli) {
            cdmModeSdk.addEventListener("click", function () {
                currentCdmMode = "sdk";
                cdmModeSdk.classList.add("active");
                cdmModeSdk.setAttribute("aria-pressed", "true");
                cdmModeCli.classList.remove("active");
                cdmModeCli.setAttribute("aria-pressed", "false");
                updateCdmSnippet();
            });
            cdmModeCli.addEventListener("click", function () {
                currentCdmMode = "cli";
                cdmModeCli.classList.add("active");
                cdmModeCli.setAttribute("aria-pressed", "true");
                cdmModeSdk.classList.remove("active");
                cdmModeSdk.setAttribute("aria-pressed", "false");
                updateCdmSnippet();
            });
        }

        bindCopyButton(cdmSnippetCopyBtn, function () {
            return cdmCodeDisplay ? cdmCodeDisplay.textContent : "";
        }, "Copy Code", cdmMetricBadge);

        function switchCdmView(view) {
            if (view === "crf") {
                cdmOutputTabCrf.classList.add("active");
                cdmOutputTabCrf.setAttribute("aria-selected", "true");
                cdmOutputTabCrf.setAttribute("tabindex", "0");
                cdmOutputTabJson.classList.remove("active");
                cdmOutputTabJson.setAttribute("aria-selected", "false");
                cdmOutputTabJson.setAttribute("tabindex", "-1");
                cdmViewCrf.removeAttribute("hidden");
                cdmViewJson.setAttribute("hidden", "true");
            } else {
                cdmOutputTabJson.classList.add("active");
                cdmOutputTabJson.setAttribute("aria-selected", "true");
                cdmOutputTabJson.setAttribute("tabindex", "0");
                cdmOutputTabCrf.classList.remove("active");
                cdmOutputTabCrf.setAttribute("aria-selected", "false");
                cdmOutputTabCrf.setAttribute("tabindex", "-1");
                cdmViewJson.removeAttribute("hidden");
                cdmViewCrf.setAttribute("hidden", "true");
            }
            scheduleCheckCodeBlocks();
        }

        if (cdmOutputTabCrf && cdmOutputTabJson) {
            bindTablist([cdmOutputTabCrf, cdmOutputTabJson], function (tab) {
                switchCdmView(tab === cdmOutputTabCrf ? "crf" : "json");
            });
        }

        bindCopyButton(cdmCopyBtn, function () {
            return cdmJsonPre ? cdmJsonPre.textContent : "";
        }, "Copy JSON", cdmMetricBadge);

        // ---------------------------------------------------------------------
        // 3. Regulatory Compliance Auditor Panel (Read-Only Scenario Explorer)
        // ---------------------------------------------------------------------
        const audScenarioSelect = root.querySelector("#aud-scenario-select");
        const audModeSdk = root.querySelector("#aud-mode-sdk");
        const audModeCli = root.querySelector("#aud-mode-cli");
        const audSnippetTitle = root.querySelector("#aud-snippet-title");
        const audCodeDisplay = root.querySelector("#aud-code-display");
        const audSnippetCopyBtn = root.querySelector("#aud-snippet-copy-btn");
        const audMetricBadge = root.querySelector("#aud-metric-badge");
        const audOutputTabTable = root.querySelector("#aud-tab-table");
        const audOutputTabJson = root.querySelector("#aud-tab-json");
        const audViewTable = root.querySelector("#aud-view-table");
        const audViewJson = root.querySelector("#aud-view-json");
        const audJsonPre = root.querySelector("#aud-json-pre code");
        const audCopyBtn = root.querySelector("#aud-copy-btn");

        let currentAudMode = "sdk";

        function updateAudSnippet() {
            const scenario = audScenarioSelect ? audScenarioSelect.value : "part11";
            if (scenario !== "part11" && scenario !== "vpat") {
                return;
            }
            if (audSnippetTitle) {
                audSnippetTitle.textContent =
                    scenario === "part11"
                        ? "Read-Only Scenario Snippet (STUDY / REC-601)"
                        : "Read-Only Scenario Snippet (WCAG 2.1 AA / VPAT)";
            }
            if (!audCodeDisplay) return;
            if (currentAudMode === "sdk") {
                audCodeDisplay.textContent =
                    scenario === "vpat" ? SNIPPETS.sdk.vpat : SNIPPETS.sdk.audit;
                audCodeDisplay.className = "language-python";
            } else {
                audCodeDisplay.textContent = SNIPPETS.cli[scenario] || SNIPPETS.cli.part11;
                audCodeDisplay.className = "language-bash";
            }
            scheduleCheckCodeBlocks();
        }

        function executeAuditorVerification() {
            const scenario = audScenarioSelect ? audScenarioSelect.value : "part11";
            if (scenario !== "part11" && scenario !== "vpat") {
                // Selecting an unmapped scenario must preserve existing table contents and avoid throwing script exceptions.
                return;
            }

            let data = [];
            let caption = "";
            let metricText = "";

            if (scenario === "part11") {
                data = MOCK_DATA.audits;
                caption = "21 CFR Part 11 Audit Trail & Electronic Signature Chain (REC-601)";
                if (audOutputTabTable) {
                    audOutputTabTable.textContent = "Audit Trail Records";
                }
                if (audOutputTabJson) {
                    audOutputTabJson.textContent = "Signed Audit JSON";
                }
                metricText = `Simulation Preview (Deterministic Fixture) — ${data.length} Record Revisions & Electronic Signature Verified (21 CFR Part 11)`;
            } else if (scenario === "vpat") {
                data = MOCK_DATA.vpat;
                caption = "WCAG 2.1 AA Accessibility Conformance Verification";
                if (audOutputTabTable) {
                    audOutputTabTable.textContent = "VPAT Conformance Criteria";
                }
                if (audOutputTabJson) {
                    audOutputTabJson.textContent = "VPAT Conformance JSON";
                }
                metricText = "Simulation Preview (Deterministic Fixture) — WCAG 2.1 AA Accessibility Conformance (VPAT) Verified";
            }

            if (audMetricBadge) {
                rememberBaselineBadge(audMetricBadge, metricText);
                audMetricBadge.textContent = metricText;
                audMetricBadge.classList.add("active");
            }

            if (audViewTable) {
                audViewTable.innerHTML = renderDataFrameTable(data, caption);
            }

            if (audJsonPre) {
                audJsonPre.textContent = JSON.stringify(data, null, 2);
            }
            scheduleCheckCodeBlocks();
        }

        if (audScenarioSelect) {
            audScenarioSelect.addEventListener("change", function () {
                updateAudSnippet();
                executeAuditorVerification();
            });
        }

        if (audModeSdk && audModeCli) {
            audModeSdk.addEventListener("click", function () {
                currentAudMode = "sdk";
                audModeSdk.classList.add("active");
                audModeSdk.setAttribute("aria-pressed", "true");
                audModeCli.classList.remove("active");
                audModeCli.setAttribute("aria-pressed", "false");
                updateAudSnippet();
            });
            audModeCli.addEventListener("click", function () {
                currentAudMode = "cli";
                audModeCli.classList.add("active");
                audModeCli.setAttribute("aria-pressed", "true");
                audModeSdk.classList.remove("active");
                audModeSdk.setAttribute("aria-pressed", "false");
                updateAudSnippet();
            });
        }

        bindCopyButton(audSnippetCopyBtn, function () {
            return audCodeDisplay ? audCodeDisplay.textContent : "";
        }, "Copy Code", audMetricBadge);

        function switchAudView(view) {
            if (view === "table") {
                audOutputTabTable.classList.add("active");
                audOutputTabTable.setAttribute("aria-selected", "true");
                audOutputTabTable.setAttribute("tabindex", "0");
                audOutputTabJson.classList.remove("active");
                audOutputTabJson.setAttribute("aria-selected", "false");
                audOutputTabJson.setAttribute("tabindex", "-1");
                audViewTable.removeAttribute("hidden");
                audViewJson.setAttribute("hidden", "true");
            } else {
                audOutputTabJson.classList.add("active");
                audOutputTabJson.setAttribute("aria-selected", "true");
                audOutputTabJson.setAttribute("tabindex", "0");
                audOutputTabTable.classList.remove("active");
                audOutputTabTable.setAttribute("aria-selected", "false");
                audOutputTabTable.setAttribute("tabindex", "-1");
                audViewJson.removeAttribute("hidden");
                audViewTable.setAttribute("hidden", "true");
            }
            scheduleCheckCodeBlocks();
        }

        if (audOutputTabTable && audOutputTabJson) {
            bindTablist([audOutputTabTable, audOutputTabJson], function (tab) {
                switchAudView(tab === audOutputTabTable ? "table" : "json");
            });
        }

        bindCopyButton(audCopyBtn, function () {
            return audJsonPre ? audJsonPre.textContent : "";
        }, "Copy JSON", audMetricBadge);

        // Render default deterministic simulation previews immediately on load
        updateIeSnippet();
        executeIntegrationQuery();
        updateCdmSnippet();
        executeCdmValidation();
        updateAudSnippet();
        executeAuditorVerification();
    }

    function init() {
        initExplorer();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
