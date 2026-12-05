from types import SimpleNamespace
from unittest.mock import MagicMock

from bs4 import BeautifulSoup

from app.cms_scraper import BahriaCMSScraper
from app.utils.enhanced_scraper import EnhancedCMSScraper


PROFILE_HTML = """
<!DOCTYPE html>
<html>
<body>
<span id="ProfileInfo_lblUsername">01-000000-001</span>
<span id="ProfileInfo_lblName">SYNTHETIC STUDENT</span>
<span id="ProfileInfo_lblEmail">01-000000-001@student.example.edu</span>
<table class="info">
    <tr>
        <th>Enrollment</th>
        <td>01-000000-001</td>
        <th>Registration No.</th>
        <td>00000</td>
    </tr>
    <tr>
        <th>Name</th>
        <td>SYNTHETIC STUDENT</td>
        <th>Father Name</th>
        <td>SYNTHETIC PARENT</td>
    </tr>
    <tr>
        <th>Program</th>
        <td>BS (CS)</td>
        <th>Degree Duration</th>
        <td>4 Years</td>
    </tr>
    <tr>
        <th>Intake Semester</th>
        <td>Fall-2024</td>
        <th>Max Semester</th>
        <td>Spring-2030</td>
    </tr>
    <tr>
        <th>Mobile No.</th>
        <td>000-0000000</td>
        <th>Phone No.</th>
        <td>0000000000</td>
    </tr>
    <tr>
        <th>Personal Email</th>
        <td>student@example.test</td>
        <th>University Email</th>
        <td>01-000000-001@student.example.edu</td>
    </tr>
    <tr>
        <th>Current Address</th>
        <td colspan="3">Example Street</td>
    </tr>
    <tr>
        <th>Permanent Address</th>
        <td colspan="3">Example Street</td>
    </tr>
</table>
</body>
</html>
"""


UPDATED_PROFILE_HTML = """
<!DOCTYPE html>
<html>
<head><title>Profile Information - Bahria University</title></head>
<body>
<span class="name" id="ProfileInfo_lblUsername">01-000000-001</span>
<span class="name" id="ProfileInfo_lblName">SYNTHETIC STUDENT</span>
<span class="email" id="ProfileInfo_lblEmail">01-000000-001@student.example.edu</span>
<div class="sp">
  <div class="sp-hero">
    <img alt="Student Photo" class="sp-photo" src="../Common/StudentPicture.ashx?v=test" />
    <div>
      <h2>SYNTHETIC STUDENT</h2>
      <div class="sp-sub"><span class="glyphicon glyphicon-education"></span> BACHELOR OF SCIENCE IN COMPUTER SCIENCE</div>
      <div class="sp-sub"><span class="glyphicon glyphicon-envelope"></span> 01-000000-001@student.example.edu</div>
      <div class="sp-chips">
        <span class="sp-status sp-status-active">Active</span>
        <span class="sp-chip">Enrollment: <b>01-000000-001</b></span>
        <span class="sp-chip">Program: <b>BS (CS)</b></span>
        <span class="sp-chip">Intake: <b>Fall-2024</b></span>
      </div>
    </div>
  </div>
  <div class="sp-grid">
    <section class="sp-card">
      <h3>Academic Information</h3>
      <dl class="sp-fields">
        <div class="sp-field"><dt>Enrollment</dt><dd>01-000000-001</dd></div>
        <div class="sp-field"><dt>Registration No.</dt><dd>12345</dd></div>
        <div class="sp-field"><dt>Program</dt><dd>BS (CS)</dd></div>
        <div class="sp-field"><dt>Department</dt><dd>Computer Science</dd></div>
        <div class="sp-field"><dt>Institute</dt><dd>Bahria University Karachi Campus</dd></div>
        <div class="sp-field"><dt>Degree Duration</dt><dd>4 Years</dd></div>
        <div class="sp-field"><dt>Intake Semester</dt><dd>Fall-2024</dd></div>
        <div class="sp-field"><dt>Max Semester</dt><dd>Spring-2030</dd></div>
        <div class="sp-field"><dt>Status</dt><dd><span class="sp-status sp-status-active">Active</span></dd></div>
      </dl>
    </section>
    <section class="sp-card">
      <h3>Personal Information</h3>
      <dl class="sp-fields">
        <div class="sp-field"><dt>Name</dt><dd>SYNTHETIC STUDENT</dd></div>
        <div class="sp-field"><dt>Father Name</dt><dd>SYNTHETIC PARENT</dd></div>
        <div class="sp-field"><dt>Mobile No.</dt><dd>0000-0000000</dd></div>
        <div class="sp-field"><dt>Phone No.</dt><dd>0000000000</dd></div>
        <div class="sp-field"><dt>University Email</dt><dd>01-000000-001@student.example.edu</dd></div>
        <div class="sp-field">
          <dt>Personal Email</dt>
          <dd>
            student@example.test
            <span class="sp-action"><a href="javascript:__doPostBack('ctl00$BodyPH$fvStudent$ctl04','')">Update</a></span>
          </dd>
        </div>
        <div class="sp-field">
          <dt>LinkedIn Profile</dt>
          <dd>
            https://www.linkedin.com/in/synthetic-student/
            <span class="sp-action"><a href="javascript:__doPostBack('ctl00$BodyPH$fvStudent$ctl08','')">Update</a></span>
          </dd>
        </div>
      </dl>
    </section>
    <section class="sp-card sp-card-wide">
      <h3>Address</h3>
      <dl class="sp-fields">
        <div class="sp-field"><dt>Current Address</dt><dd>123 Example Street</dd></div>
        <div class="sp-field"><dt>Permanent Address</dt><dd>456 Permanent Road</dd></div>
      </dl>
    </section>
  </div>
</div>
</body>
</html>
"""


UPDATED_DASHBOARD_HTML = """
<!DOCTYPE html>
<html>
<head><title>Dashboard - Bahria University</title></head>
<body>
<span class="name" id="ProfileInfo_lblUsername">01-000000-001</span>
<a href="Logoff.aspx?v=token" id="ProfileInfo_hlLogoff">Sign Out</a>
<div class="sd">
  <div class="sd-hero">
    <div class="sd-hero-main">
      <div class="sd-greeting">Good Afternoon, welcome back</div>
      <h2>SYNTHETIC STUDENT</h2>
      <div class="sd-chips">
        <span class="sd-chip">Enrollment: <b>01-000000-001</b></span>
        <span class="sd-chip">Program: <b>BS (CS)</b></span>
        <span class="sd-status sp-status-active" id="BodyPH_spanStudentStatus">Active</span>
      </div>
    </div>
  </div>
  <div class="sd-card sd-panel-tall">
    <div class="sd-card-head"><h3>Attendance Summary</h3><span id="BodyPH_spanAttendanceSemester">Fall-2026</span></div>
    <div class="sd-att" id="BodyPH_divAttendanceSummaryChart">
      <div class="sd-att-side">
        <div class="sd-kv"><span class="sd-kv-label">Present Hours</span><span id="sdPresentHours">100</span></div>
        <div class="sd-kv"><span class="sd-kv-label">Absent Hours</span><span id="sdAbsentHours">10</span></div>
      </div>
    </div>
  </div>
</div>
<script>renderAttendanceSemester({"courses":[]});</script>
</body>
</html>
"""


def test_parse_profile_fields():
    scraper = EnhancedCMSScraper.__new__(EnhancedCMSScraper)
    profile_data = scraper.parse_profile(BeautifulSoup(PROFILE_HTML, 'html.parser'))

    assert profile_data is not None
    assert profile_data['enrollment'] == '01-000000-001'
    assert profile_data['registration_no'] == '00000'
    assert profile_data['name'] == 'SYNTHETIC STUDENT'
    assert profile_data['father_name'] == 'SYNTHETIC PARENT'
    assert profile_data['program'] == 'BS (CS)'
    assert profile_data['mobile_no'] == '000-0000000'
    assert profile_data['personal_email'] == 'student@example.test'
    assert profile_data['current_address'] == 'Example Street'
    assert profile_data['cms_username'] == '01-000000-001'


def test_parse_profile_updated_ui():
    scraper = EnhancedCMSScraper.__new__(EnhancedCMSScraper)
    profile_data = scraper.parse_profile(BeautifulSoup(UPDATED_PROFILE_HTML, 'html.parser'))

    assert profile_data is not None
    assert profile_data['enrollment'] == '01-000000-001'
    assert profile_data['registration_no'] == '12345'
    assert profile_data['program'] == 'BS (CS)'
    assert profile_data['program_full'] == 'BACHELOR OF SCIENCE IN COMPUTER SCIENCE'
    assert profile_data['department'] == 'Computer Science'
    assert profile_data['institute'] == 'Bahria University Karachi Campus'
    assert profile_data['campus'] == 'Bahria University Karachi Campus'
    assert profile_data['degree_duration'] == '4 Years'
    assert profile_data['intake_semester'] == 'Fall-2024'
    assert profile_data['max_semester'] == 'Spring-2030'
    assert profile_data['status'] == 'Active'
    assert profile_data['name'] == 'SYNTHETIC STUDENT'
    assert profile_data['father_name'] == 'SYNTHETIC PARENT'
    assert profile_data['mobile_no'] == '0000-0000000'
    assert profile_data['phone_no'] == '0000000000'
    assert profile_data['university_email'] == '01-000000-001@student.example.edu'
    assert profile_data['personal_email'] == 'student@example.test'
    assert profile_data['linkedin_profile'] == 'https://www.linkedin.com/in/synthetic-student/'
    assert profile_data['current_address'] == '123 Example Street'
    assert profile_data['permanent_address'] == '456 Permanent Road'
    assert profile_data['cms_username'] == '01-000000-001'


def test_parse_profile_ignores_empty_action_placeholders():
    html = """
    <div class="sp">
      <div class="sp-grid">
        <section class="sp-card">
          <dl class="sp-fields">
            <div class="sp-field">
              <dt>LinkedIn Profile</dt>
              <dd>
                <span class="text-muted">Not set</span>
                <span class="sp-action"><a href="javascript:__doPostBack('add','')">Add</a></span>
              </dd>
            </div>
          </dl>
        </section>
      </div>
    </div>
    """
    scraper = BahriaCMSScraper.__new__(BahriaCMSScraper)
    profile_data = scraper.parse_profile(BeautifulSoup(html, 'html.parser'))
    assert profile_data is not None
    assert 'linkedin_profile' not in profile_data


def test_parse_attendance_summary_detects_updated_dashboard_as_stale_token():
    scraper = EnhancedCMSScraper.__new__(EnhancedCMSScraper)
    result = scraper.parse_attendance_summary(BeautifulSoup(UPDATED_DASHBOARD_HTML, 'html.parser'))
    assert result == 'STALE_TOKEN'


def test_is_logged_in_cms_and_verify_login_updated_ui():
    scraper = BahriaCMSScraper.__new__(BahriaCMSScraper)
    scraper.timetable_url = 'https://cms.bahria.edu.pk/Sys/Student/CourseRegistration/TimeTable.aspx'

    dash_resp = SimpleNamespace(
        url='https://cms.bahria.edu.pk/Sys/Student/Dashboard.aspx',
        headers={},
        text=UPDATED_DASHBOARD_HTML,
        raise_for_status=lambda: None,
    )
    scraper._request = MagicMock(return_value=dash_resp)
    assert scraper._is_logged_in_cms() is True

    tt_resp = SimpleNamespace(
        url='https://cms.bahria.edu.pk/Sys/Student/CourseRegistration/TimeTable.aspx',
        headers={},
        text='<html><head><title>Time Table - Bahria University</title></head><body><span id="ProfileInfo_lblUsername">01-000000-001</span></body></html>',
        raise_for_status=lambda: None,
    )
    scraper._request = MagicMock(return_value=tt_resp)
    assert scraper.verify_login() is True

    login_resp = SimpleNamespace(
        url='https://cms.bahria.edu.pk/Logins/Student/Login.aspx',
        headers={},
        text='<input id="tbEnrollment" /><input id="tbPassword" />',
        raise_for_status=lambda: None,
    )
    scraper._request = MagicMock(return_value=login_resp)
    assert scraper._is_logged_in_cms() is False
    assert scraper.verify_login() is False
