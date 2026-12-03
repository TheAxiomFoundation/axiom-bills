"""District of Columbia LIMS detail fixture used by scraper and selector tests."""

DETAIL = {
    "legislationId": 56820,
    "legislationNumber": "B26-0001",
    "title": "Rent Stabilized Housing Inflation Protection Continuation Emergency Amendment Act of 2025",
    "shortDescription": None,
    "legislationTracker": [
        {
            "statusDescription": "Introduced",
            "statusCode": 2,
            "status": "Completed",
            "displayOrder": 1,
        },
        {
            "statusDescription": "Final Reading",
            "statusCode": 2,
            "status": "Completed",
            "displayOrder": 3,
        },
        {
            "statusDescription": "Enacted",
            "statusCode": 2,
            "status": "Completed",
            "displayOrder": 5,
        },
    ],
    "introducerSummary": {
        "legislationNumber": "B26-0001",
        "summaryDataList": [
            {
                "label": "Introduced by",
                "content": 'Councilmember <a href="/introducerDetail/198/26" target="_blank">R. White</a>',
                "url": None,
            },
            {
                "label": "Act Number",
                "content": "A26-0003, Expires on May 04, 2025",
                "url": None,
            },
        ],
    },
    "legislationHistory": [
        {
            "legislationId": 56820,
            "date": "Jan 06, 2025",
            "sortDate": "2025-01-06T00:00:00",
            "type": "Introduction",
            "data": {
                "introducers": [
                    {
                        "id": 198,
                        "name": "White, Robert C. Jr.",
                        "title": "Councilmember",
                        "formalName": "R. White",
                        "introducerTypeId": 1,
                    }
                ],
                "introductionPlace": "Office of the Secretary",
                "documentURL": "/downloads/LIMS/56820/Introduction/B26-0001-Introduction.pdf?Id=203761",
            },
            "actionText": "B26-0001 Introduced by Councilmember R. White at Office of the Secretary",
            "actionURL": "/downloads/LIMS/56820/Introduction/B26-0001-Introduction.pdf?Id=203761",
            "legislationNumber": "B26-0001",
            "sortOrder": 1,
        },
        {
            "legislationId": 56820,
            "date": "Jan 07, 2025",
            "sortDate": "2025-01-07T00:00:00",
            "type": "CommitteeReferral",
            "data": {
                "referredToCommittee": [{"id": 49, "name": "Retained by the Council"}]
            },
            "actionText": "Retained by the Council",
            "actionURL": None,
            "legislationNumber": "B26-0001",
            "sortOrder": 2,
        },
        {
            "legislationId": 56820,
            "date": "Jan 07, 2025",
            "sortDate": "2025-01-07T00:00:00",
            "type": "MeetingVoting",
            "data": {
                "meetingDescription": "Legislative Meeting",
                "meetingActions": [
                    {
                        "meetingAction": "Final Reading",
                        "documentType": "Enrollment",
                        "documentUrl": "/downloads/LIMS/56820/Meeting1/Enrollment/B26-0001-Enrollment1.pdf?Id=204336",
                        "voteResult": "Approved",
                        "additionalInformation": "",
                    }
                ],
            },
            "actionText": "Legislative Meeting",
            "actionURL": None,
            "legislationNumber": "B26-0001",
            "sortOrder": 3,
        },
        {
            "legislationId": 56820,
            "date": "Jan 23, 2025",
            "sortDate": "2025-01-23T00:00:00",
            "type": "TransmittedToMayor",
            "data": {
                "transmittedDate": "2025-01-23T00:00:00",
                "responseDate": "2025-02-06T00:00:00",
            },
            "actionText": "Transmitted to Mayor, Response Due on Feb 06, 2025",
            "actionURL": None,
            "legislationNumber": "B26-0001",
            "sortOrder": 4,
        },
        {
            "legislationId": 56820,
            "date": "Feb 03, 2025",
            "sortDate": "2025-02-03T00:00:00",
            "type": "SignedEnacted",
            "data": {
                "documentURL": "/downloads/LIMS/56820/Signed_Act/B26-0001-Signed_Act.pdf?Id=205769"
            },
            "actionText": "Signed by the Mayor and Enacted with Act Number A26-0003, Expires on May 04, 2025",
            "actionURL": "/downloads/LIMS/56820/Signed_Act/B26-0001-Signed_Act.pdf?Id=205769",
            "legislationNumber": "B26-0001",
            "sortOrder": 5,
        },
        {
            "legislationId": 56820,
            "date": "Feb 07, 2025",
            "sortDate": "2025-02-07T00:00:00",
            "type": "ActPublished",
            "data": {
                "actNumber": "A26-0003",
                "dCRegisterURL": "https://www.dcregs.dc.gov/Common/DCMR/NoticeDetail.aspx?NoticeId=N150834",
            },
            "actionText": "Act A26-0003 Published in DC Register Vol 72 and Page 001133, Expires on May 04, 2025",
            "actionURL": None,
            "legislationNumber": "B26-0001",
            "sortOrder": 6,
        },
    ],
    "otherDocuments": [
        {
            "legislationDocumentId": 171498,
            "documentTypeId": 2,
            "documentTypeName": "Memorandum",
            "documentTitle": "B26-0001_Memorandum",
            "url": "/downloads/LIMS/56820/Memo/B26-0001_Memorandum.pdf?Id=203762",
        }
    ],
    "relatedLegislation": [],
    "statusId": 15,
    "status": "Act Published",
    "tag": "Law",
    "legislationTextUrl": "/downloads/LIMS/56820/Introduction/B26-0001-Introduction.pdf?Id=203761",
    "additionalInformation": None,
    "lawNumber": None,
    "resolutionNumber": None,
    "actNumber": "A26-0003",
}
