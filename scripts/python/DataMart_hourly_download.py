import os
import datetime
import sys
import time
import requests
import itertools
from bs4 import BeautifulSoup
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import pandas as pd
import numpy as np
import NRUtil.NRObjStoreUtil as NRObjStoreUtil
import pytz
import jwt

import logging
import logging.config

# setup the logging
cur_path = os.path.dirname(__file__)
log_config_path = os.path.join(cur_path, 'logging.config')

logging.config.fileConfig(log_config_path, disable_existing_loggers=False)
LOGGER = logging.getLogger(__name__)
LOGGER.info(f"starting {__name__}")

# Preserve the existing fixed UTC-7 timestamps in hourly files.
BC_TZ = pytz.FixedOffset(-420)

def isnumber(x):
    try:
        if str(float(x)) != 'nan':
            return True
        else:
            return False
    except:
        return False

def objstore_to_df(objpath,onprem=False):
    LOGGER.info(f"objstore_to_df retrieving file from {objpath}")
    filename = objpath.split("/")[-1]
    filetype = filename.split(".")[-1]
    if onprem:
        local_path = objpath
    else:
        local_folder = 'raw_data/temp_file'
        if not os.path.exists(local_folder):
            os.makedirs(local_folder)
        local_path = os.path.join(local_folder,filename)
        try:
            ostore.get_object(local_path=local_path, file_path=objpath)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            print("Exiting with Code 99 to trigger workflow runner replacement...", file=sys.stderr)
            sys.exit(99)  # Special exit code for network block
        # for attempt in range(3):
        #     try:
        #         ostore.get_object(local_path=local_path, file_path=objpath)
        #         print(f"Successfully retrieved {objpath} on attempt {attempt + 1}.")
        #         break
        #     except Exception as e:
        #         if attempt == 2:
        #             print(f"Failed after {3} attempts.")
        #         print(f"Attempt {attempt + 1} failed: {e}. Retrying in {2}s...")
        #         time.sleep(2)

    match filetype:
        case 'csv':
            output = pd.read_csv(local_path)
        case 'parquet':
            output = pd.read_parquet(local_path)
    if not onprem:
        os.remove(local_path)

    return output

def df_to_objstore(df, objpath, onprem=False):
    LOGGER.info(f"df_to_objstore writing dataframe to {objpath}")
    filename = objpath.split("/")[-1]
    filetype = filename.split(".")[-1]
    if onprem:
        local_path = objpath
    else:
        local_folder = 'raw_data/temp_file'
        if not os.path.exists(local_folder):
            os.makedirs(local_folder)
        local_path = os.path.join(local_folder,filename)
    match filetype:
        case 'csv':
            df.to_csv(local_path)
        case 'parquet':
            df.to_parquet(local_path)
    if not onprem:
        ostore.put_object(local_path=local_path, ostore_path=objpath)
        os.remove(local_path)

def generate_token(role="web_user"):
    secret = os.getenv("JWT_SECRET")
    if not secret:
        raise RuntimeError("JWT_SECRET environment variable is required")

    payload = {
        "role": role,
        "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1),
        "iat": datetime.datetime.now(datetime.UTC)
    }
    return jwt.encode(payload, secret, algorithm="HS256")

#Search for desired variables in xml file, grab associated values:
def retrieve_xml_values(xml_file,var_names):
    tree = ET.parse(xml_file)
    root = tree.getroot()
    output = pd.DataFrame(data=None,columns=var_names)
    for child in root.iter():
        if 'name' in child.attrib:
            if child.attrib['name'] in var_names:
                output.loc[0,child.attrib['name']] = child.attrib['value']
    return output

def station_metadata_from_root(root):
    values = {
        child.attrib['name']: child.attrib['value']
        for child in root.iter()
        if 'name' in child.attrib and 'value' in child.attrib
    }
    return {
        'station_code': values['stn_id'],
        'name': values['stn_nam'],
        'agency': values['data_pvdr'],
        'network': values['data_pvdr'],
        'latitude': float(values['lat']),
        'longitude': float(values['long']),
        'elevation': float(values['stn_elev']),
    }

def url_exists(url):
    """
    Checks if a URL exists by sending a HEAD request.
    Returns True for status codes in the 2xx or 3xx range,
    and False for client errors (4xx) or server errors (5xx),
    or connection issues.
    """
    try:
        # Use allow_redirects=True to handle redirects, which are common for URLs like http://google.com
        response = requests.head(url, allow_redirects=True)
        #response = requests.head(url, allow_redirects=True, timeout=0.1)
        # Check if the status code indicates success (2xx) or redirection (3xx)
        return 200 <= response.status_code < 400
    except requests.exceptions.RequestException:
        # This handles ConnectionError, HTTPError, Timeout, etc.
        return False

# Caches the scraped directory listings
# Format: { "parent_url/": {"child_dir1/", "child_dir2/", "file1.csv"} }
dir_listings_cache = {}
failed_paths = set()

def get_directory_contents(dir_url):
    """Fetches a directory index page and returns a set of all found links."""
    if dir_url in dir_listings_cache:
        return dir_listings_cache[dir_url]

    print(f"Scraping directory contents for: {dir_url}")
    try:
        response = requests.get(dir_url, timeout=5)
        if response.status_code != 200:
            return None

        soup = BeautifulSoup(response.text, 'html.parser')
        links = set()

        for a_tag in soup.find_all('a', href=True):
            href = a_tag['href']
            # Normalize absolute/relative links to pure trailing name or full path
            clean_name = href.split('/')[-1] if not href.endswith('/') else href.split('/')[-2] + '/'
            links.add(clean_name)

        dir_listings_cache[dir_url] = links
        return links
    except requests.RequestException:
        return None

def get_station_codes(dir_url):
    """Return station directory names from a DataMart directory index."""
    contents = get_directory_contents(dir_url)
    if contents is None:
        raise RuntimeError(f"Unable to retrieve station directory: {dir_url}")

    station_codes = sorted(
        link.rstrip('/')
        for link in contents
        if link.rstrip('/').isdigit()
    )
    if not station_codes:
        raise ValueError(f"No station directories found at {dir_url}")
    return station_codes

def fetch_station_metadata(url_template, date_str, station_codes):
    """Fetch one available XML per station to collect metadata even for cached data."""
    stations = {}
    for station_code in station_codes:
        station_dir_url = os.path.join(
            url_template.format(date_str=date_str),
            station_code,
            '',
        )
        contents = get_directory_contents(station_dir_url)
        if contents is None:
            raise RuntimeError(f"Unable to retrieve station files: {station_dir_url}")

        xml_files = sorted(filename for filename in contents if filename.endswith('.xml'))
        if not xml_files:
            LOGGER.warning(f"No XML station metadata available at {station_dir_url}")
            continue

        response = requests.get(os.path.join(station_dir_url, xml_files[-1]), timeout=10)
        response.raise_for_status()
        station = station_metadata_from_root(ET.fromstring(response.content))
        stations[station['station_code']] = station
    return stations

def get_existing_station_codes(station_codes, token):
    if not station_codes:
        return set()

    url = "https://rfc-db-dev.apps.silver.devops.gov.bc.ca/stations"
    response = requests.get(
        url,
        params={
            "select": "station_code",
            "station_code": f"in.({','.join(station_codes)})",
        },
        headers={
            "Accept-Profile": "asp",
            "Authorization": f"Bearer {token}",
        },
    )
    response.raise_for_status()
    return {station['station_code'] for station in response.json()}

def get_progressive_segments(url):
    """Breaks down a URL into structural components for validation."""
    parsed = urlparse(url)
    segments = [seg for seg in os.path.dirname(parsed.path).split('/') if seg]
    filename = os.path.basename(parsed.path)
    return parsed.scheme, parsed.netloc, segments, filename

class data_config():
    def __init__(
        self,
        objfolder,
        onprem,
        stn_list,
        src_stn_list,
        url_template,
        fname_template,
        var_names,
        csv_obj_path=None,
        csv_varnames=None,
    ):
        self.objfolder = objfolder
        self.csv_obj_path = csv_obj_path
        self.onprem = onprem
        self.stn_list = stn_list
        self.src_stn_list = src_stn_list
        self.url_template = url_template
        self.fname_template = fname_template
        self.var_names = var_names
        self.csv_varnames = csv_varnames
        self.station_metadata = {}

    def update_metadata(self, metadata_date=None):
        if metadata_date is None:
            raise ValueError("metadata_date must be set before updating station metadata")

        dt_range = pd.date_range(
            start=metadata_date.strftime('%Y/%m/%d 00:00'),
            end=metadata_date.strftime('%Y/%m/%d 23:00'),
            freq='h',
        )[0:metadata_date.hour + 1].tz_localize(BC_TZ).tz_convert(pytz.utc)
        date_strs = sorted(set(dt_range.strftime('%Y%m%d')))
        stations_by_date = {
            date_str: get_station_codes(
                self.url_template.format(date_str=date_str)
            )
            for date_str in date_strs
        }

        self.stn_list = sorted({
            station_code
            for station_codes in stations_by_date.values()
            for station_code in station_codes
        })
        self.src_stn_list = self.stn_list
        self.station_metadata = {}

        token = generate_token()
        missing_station_codes = set(self.stn_list) - get_existing_station_codes(
            self.stn_list,
            token,
        )
        for date_str, station_codes in stations_by_date.items():
            station_codes_to_fetch = [
                station_code
                for station_code in station_codes
                if station_code in missing_station_codes
            ]
            station_metadata = fetch_station_metadata(
                self.url_template,
                date_str,
                station_codes_to_fetch,
            )
            self.station_metadata.update(station_metadata)
            missing_station_codes.difference_update(station_metadata)

        if missing_station_codes:
            LOGGER.warning(
                "No XML metadata found for stations: "
                f"{sorted(missing_station_codes)}"
            )
        self.post_stations_to_db(token)

    def update_data(self, date):
            default_date_format = '%Y%m%d'
            dt_txt = date.strftime(default_date_format)
            LOGGER.info(f"updating data for date {dt_txt}")
            dt_range = pd.date_range(start = date.strftime('%Y/%m/%d 00:00'), end = date.strftime('%Y/%m/%d 23:00'), freq = 'h')
            #Conver dt_range to UTC since data on datamart is in UTC:
            #Limit dt_range_utc to < current time so that it is not trying to grab non-existant data:
            #dt_range_utc = dt_range[0:date.hour+1] + datetime.timedelta(hours=8)
            dt_range_utc = dt_range[0:date.hour+1].tz_localize(BC_TZ).tz_convert(pytz.utc)

            all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')
            if self.onprem == False:
                all_data_objs = ostore.list_objects(self.objfolder,return_file_names_only=True)
            else:
                all_data_objs = os.listdir(self.objfolder)
            local_file_path = 'raw_data/temp_data'
            if not os.path.exists(local_file_path):
                os.makedirs(local_file_path)
            if all_data_objpath in all_data_objs:
                #ostore.get_object(local_path=local_data_fpath, file_path=all_data_objpath)
                #output = pd.read_parquet(local_data_fpath)
                output = objstore_to_df(all_data_objpath,self.onprem)
            else:
                output_ind = pd.MultiIndex.from_product([self.src_stn_list,dt_range], names=["Station", "DateTime"])
                output = pd.DataFrame(data=None,index=output_ind,columns=self.var_names+['f_read'])

            if type(self.fname_template)!=list:
                self.fname_template=[self.fname_template]
            #Download ECCC weather observation data from DataMart, store values in dataframe:
            #Loop through each station in station list, each hour in datetime range:
            #for stn in self.src_stn_list:
            #    for dt in dt_range_utc:
            data_sources = []
            unread_mask = output['f_read'] != True
            stn_download_list = list(self.src_stn_list)
            valid_combinations = set(output[unread_mask].index)

            for stn, dt, (priority, fname) in itertools.product(stn_download_list, dt_range_utc, enumerate(self.fname_template)):
                dt_pacific = dt.tz_convert(BC_TZ).replace(tzinfo=None)
                if (stn, dt_pacific) not in valid_combinations:
                    continue
                dt_str = dt.strftime('%Y-%m-%d-%H00')
                date_str = dt.strftime(default_date_format)
                remote_location = self.url_template.format(date_str=date_str)
                filename = fname.format(stn=stn,dt_str=dt_str)
                url = os.path.join(remote_location,filename)
                local_filename = os.path.join(local_file_path,f'{stn}-{dt_str}.xml')

                data_sources.append({
                    "stn": stn,
                    "dt": dt_pacific,
                    "url": url,
                    "local_path": local_filename,  # Keeps file names unique
                    "priority": priority
                })

            existing_items = []
            for item in data_sources:
                url = item["url"]
                if not url:
                    continue

                scheme, netloc, segments, filename = get_progressive_segments(url)
                current_dir_url = f"{scheme}://{netloc}/"
                path_is_valid = True

                for segment in segments:
                    if current_dir_url in failed_paths:
                        path_is_valid = False
                        break

                    contents = get_directory_contents(current_dir_url)
                    if contents is None:
                        failed_paths.add(current_dir_url)
                        path_is_valid = False
                        break

                    expected_dir = f"{segment}/"
                    if expected_dir in contents or segment in contents:
                        current_dir_url = f"{current_dir_url}{segment}/"
                    else:
                        path_is_valid = False
                        break

                if path_is_valid:
                    final_contents = get_directory_contents(current_dir_url)
                    if final_contents and filename in final_contents:
                        existing_items.append(item)  # Only keep verified URLs

            best_items_by_path = {}
            for item in existing_items:
                path = item.get("local_path")
                priority = item.get("priority", float('inf')) # Fallback if priority missing

                if path not in best_items_by_path:
                    best_items_by_path[path] = item
                else:
                    # Compare current item's priority to the previously stored item
                    if priority < best_items_by_path[path].get("priority", float('inf')):
                        best_items_by_path[path] = item
            data_items = list(best_items_by_path.values())

            for item in data_items:
                stn = item["stn"]
                dt_pacific = item["dt"]
                url = item["url"]
                local_filename = item["local_path"]

                LOGGER.info(f"Downloading url: {url}")
                try:
                    with requests.get(url, stream=True) as r:
                        r.raise_for_status()  # Raise an error for bad responses
                        with open(local_filename, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                f.write(chunk)
                    LOGGER.info(f"Download succeeded for {url}")

                    if os.path.exists(local_filename):
                        output.loc[(stn, dt_pacific), self.var_names] = retrieve_xml_values(local_filename, self.var_names).values
                        output.loc[(stn, dt_pacific), 'f_read'] = True
                        os.remove(local_filename)
                except requests.exceptions.RequestException as e:
                    LOGGER.error(f"Failed to download {url}: {e}")

            #Save dataframe to parquet file and send to object store:
            #output.to_parquet(local_data_fpath)
            #ostore.put_object(local_path=local_data_fpath, ostore_path=all_data_objpath)
            df_to_objstore(output, all_data_objpath, self.onprem)

    def update_data_old(self, date):
        default_date_format = '%Y%m%d'
        dt_txt = date.strftime(default_date_format)
        LOGGER.info(f"updating data for date {dt_txt}")
        dt_range = pd.date_range(start = date.strftime('%Y/%m/%d 00:00'), end = date.strftime('%Y/%m/%d 23:00'), freq = 'h')
        #Conver dt_range to UTC since data on datamart is in UTC:
        #Limit dt_range_utc to < current time so that it is not trying to grab non-existant data:
        #dt_range_utc = dt_range[0:date.hour+1] + datetime.timedelta(hours=8)
        dt_range_utc = dt_range[0:date.hour+1].tz_localize(BC_TZ).tz_convert(pytz.utc)

        all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')
        if self.onprem == False:
            all_data_objs = ostore.list_objects(self.objfolder,return_file_names_only=True)
        else:
            all_data_objs = os.listdir(self.objfolder)
        local_file_path = 'raw_data/temp_data'
        if not os.path.exists(local_file_path):
            os.makedirs(local_file_path)
        if all_data_objpath in all_data_objs:
            #ostore.get_object(local_path=local_data_fpath, file_path=all_data_objpath)
            #output = pd.read_parquet(local_data_fpath)
            output = objstore_to_df(all_data_objpath,self.onprem)
        else:
            output_ind = pd.MultiIndex.from_product([self.src_stn_list,dt_range], names=["Station", "DateTime"])
            output = pd.DataFrame(data=None,index=output_ind,columns=self.var_names+['f_read'])

        if type(self.fname_template)!=list:
            self.fname_template=[self.fname_template]
        #Download ECCC weather observation data from DataMart, store values in dataframe:
        #Loop through each station in station list, each hour in datetime range:
        #for stn in self.src_stn_list:
        #    for dt in dt_range_utc:
        stn_download_list = list(self.src_stn_list)
        valid_url_list = list()
        skip_date = list()
        for dt in dt_range_utc:
            dt_pacific = dt.tz_convert(BC_TZ).replace(tzinfo=None)
            dt_str = dt.strftime('%Y-%m-%d-%H00')
            if dt.day in skip_date:
                LOGGER.info(f"Skipping {dt_str}")
                continue
            date_str = dt.strftime(default_date_format)
            remote_location = self.url_template.format(date_str=date_str)
            if remote_location not in valid_url_list:
                if url_exists(remote_location):
                    valid_url_list.append(remote_location)
                    LOGGER.info(f"URL {remote_location} exists, proceeding with download")
                else:
                    skip_date.append(dt.day)
                    LOGGER.info(f"URL {remote_location} for {date_str} does not exist, skipping to next date")
                    continue
            for stn in stn_download_list:
                #Format html string for data location:
                fname = [str.format(stn=stn,dt_str=dt_str) for str in self.fname_template]
                #file names differs between manual and automated stations, try both:
                full_url = [os.path.join(remote_location,filename) for filename in fname]
                stn_url = os.path.dirname(full_url[0])
                if stn_url not in valid_url_list:
                    if url_exists(stn_url):
                        valid_url_list.append(stn_url)
                    else:
                        LOGGER.info(f"URL for {stn} {stn_url} does not exist, skipping to next station")
                        stn_download_list.remove(stn)
                        continue
                local_filename = os.path.join(local_file_path,f'{stn}-{dt_str}.xml')

                #Download file and write to local file name:
                #Check if file for station/time has already been read in, skip file download if so:
                if output.loc[(stn, dt_pacific),'f_read']!=True:
                    #Try filename format for automatic station, else try format for manual station:
                    for url in full_url:
                        if url_exists(url):
                            LOGGER.info(f"Downloading url: {url}")
                            with requests.get(url, stream=True) as r:
                                with open(local_filename, 'wb') as f:
                                    for chunk in r.iter_content(chunk_size=8192):
                                        f.write(chunk)
                                LOGGER.info(f"Download succeeded")
                                break
                        else:
                            LOGGER.info(f"URL does not exist: {url}")
                    #If file was downloaded succefully, write variables to dataframe:
                    if os.path.exists(local_filename):
                        output.loc[(stn, dt_pacific),self.var_names] = retrieve_xml_values(local_filename,self.var_names).values
                        #Set f_read to True so script does not re-download file in subsequent runs:
                        output.loc[(stn, dt_pacific),'f_read'] = True
                        os.remove(local_filename)

        #Save dataframe to parquet file and send to object store:
        #output.to_parquet(local_data_fpath)
        #ostore.put_object(local_path=local_data_fpath, ostore_path=all_data_objpath)
        df_to_objstore(output, all_data_objpath, self.onprem)

    def write_data(self,date):
        if self.csv_obj_path is not None and self.csv_varnames is not None:
            objpath = self.csv_obj_path
            for src_varname, out_varname in self.csv_varnames.items():
                dt_txt = date.strftime('%Y%m%d')
                all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')
                #Reformat data for each variable into their own dataframes:
                data = objstore_to_df(all_data_objpath,self.onprem)
                output = data.loc[:,src_varname].unstack(0).reindex(columns=self.src_stn_list)

                #Remove non-numeric (and nan) values:
                output[~output.map(isnumber)] = ''

                #Set local and object store filepaths:
                output_obj = os.path.join(objpath,f'{out_varname}_{dt_txt}.csv')

                #Rename station names (for when our desired station names differ from source files):
                output.columns = self.stn_list

                #Save temperature/precip dataframes as csv files and send to object store:
                df_to_objstore(output,output_obj,self.onprem)

    def post_to_db(self, date, table_name, token, strip_station_prefix=True):
        dt_txt = date.strftime('%Y%m%d')
        all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')
        data = objstore_to_df(all_data_objpath,self.onprem)
        data = data.reset_index()[['Station','DateTime','air_temp','pcpn_amt_pst1hr','f_read']]
        data = data.rename(columns={'Station':'station_code',
                                    'DateTime':'datetime',
                                    'air_temp':'ta',
                                    'pcpn_amt_pst1hr':'pc',
                                    'f_read':'f_read'})
        if strip_station_prefix:
            data['station_code'] = data['station_code'].str[1:]
        data['datetime'] = data['datetime'].dt.tz_localize(BC_TZ).dt.tz_convert(pytz.utc)

        data['datetime'] = data['datetime'].dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        data['ta'] = pd.to_numeric(data['ta'], errors='coerce')
        data['pc'] = pd.to_numeric(data['pc'], errors='coerce')
        data = data.replace({pd.NA: None, np.nan: None})
        payload = data.to_dict(orient='records')

        base_url = "https://rfc-db-dev.apps.silver.devops.gov.bc.ca"
        #table_name = "eccc_raw"
        url = f"{base_url}/{table_name}"
        schema = "asp"

        headers = {
        "Content-Type": "application/json",
        "Content-Profile": schema,  # Specify the 'data' schema for the insert
        "Prefer": "resolution=merge-duplicates", # This enables UPSERT logic
        "Authorization": f"Bearer {token}"
        }
        chunk_size = 10000
        chunked_list = [payload[i:i + chunk_size] for i in range(0, len(payload), chunk_size)]
        for chunk in chunked_list:
            response = requests.post(url, json=chunk, headers=headers)
            if response.status_code == 201:
                print("Success: Data inserted.")
            else:
                print(f"Error {response.status_code}: {response.text}")

    def post_stations_to_db(self, token):
        if not self.station_metadata:
            return

        base_url = "https://rfc-db-dev.apps.silver.devops.gov.bc.ca"
        url = f"{base_url}/stations"
        headers = {
            "Content-Type": "application/json",
            "Accept-Profile": "asp",
            "Content-Profile": "asp",
            "Authorization": f"Bearer {token}",
        }
        existing_codes = get_existing_station_codes(
            list(self.station_metadata),
            token,
        )
        new_stations = [
            station
            for station_code, station in self.station_metadata.items()
            if station_code not in existing_codes
        ]
        if not new_stations:
            return

        headers["Prefer"] = "resolution=ignore-duplicates"
        response = requests.post(url, json=new_stations, headers=headers)
        response.raise_for_status()

    def upsert_to_db(self, date):
        dt_txt = date.strftime('%Y%m%d')
        all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')
        #Reformat data for each variable into their own dataframes:
        data = objstore_to_df(all_data_objpath,self.onprem)
        output = data.reset_index()
        output = output.rename(columns={'Station':'station_code',
                                        'DateTime':'datetime',
                                        'air_temp':'ta',
                                        'pcpn_amt_pst1hr':'pc'})
        output = output[['station_code','datetime','ta','pc']]
        output['station_code'] = output['station_code'].str[1:]
        output['datetime'] = output['datetime'].dt.tz_localize(BC_TZ).dt.tz_convert(pytz.utc)
        output['datetime'] = output['datetime'].dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        output = output.replace({pd.NA: None, np.nan: None})
        payload = output.to_dict(orient='records')

        #base_url = "https://rfc-database.apps.silver.devops.gov.bc.ca"
        base_url = "http://localhost:3000"
        url = f"{base_url}/eccc_raw"
        schema = "asp"
        table_name = "measurements"
        headers = {
            "Content-Type": "application/json",
            "Content-Profile": schema,  # Specify the 'data' schema for the insert
            "Prefer": "resolution=merge-duplicates" # This enables UPSERT logic
            #"Authorization": f"Bearer {token}"
        }
        response = requests.post(url, json=payload, headers=headers)

    def check_for_missing_data(self, date):
        default_date_format = '%Y%m%d'
        check_date = date.replace(hour=23) - datetime.timedelta(days=1)
        local_file_path = 'raw_data/temp_data'
        if not os.path.exists(local_file_path):
            os.makedirs(local_file_path)

        if self.onprem == False:
            all_data_objs = ostore.list_objects(self.objfolder,return_file_names_only=True)
        else:
            all_data_objs = os.listdir(self.objfolder)

        complete = False
        missing_date_list = list()
        while complete == False and len(missing_date_list)<=5:
            dt_txt = check_date.strftime('%Y%m%d')
            all_data_objpath = os.path.join(self.objfolder,f'{dt_txt}.parquet')

            if all_data_objpath in all_data_objs:
                #ostore.get_object(local_path=local_data_fpath, file_path=all_data_objpath)
                #output = pd.read_parquet(local_data_fpath)
                output_check = objstore_to_df(all_data_objpath,self.onprem)
                stn_count = output_check.index.get_level_values('Station').nunique()
                if output_check.groupby(level='DateTime')['f_read'].sum().min() < 0.9*stn_count:
                    missing_date_list.append(check_date)
                    check_date = check_date - datetime.timedelta(days=1)
                else:
                    complete = True
            else:
                missing_date_list.append(check_date)
                check_date = check_date - datetime.timedelta(days=1)
        return missing_date_list


if __name__ == '__main__':
    ostore = NRObjStoreUtil.ObjectStoreUtil()

    # default is to use today's date
    days_back = int(os.getenv('DEFAULT_DAYS_FROM_PRESENT', 0))
    #days_back = 1
    # Keep download windows on the fixed UTC-7 clock used by existing files.
    current_date = datetime.datetime.now(BC_TZ)- datetime.timedelta(days=days_back)
    LOGGER.info(f"Current datetime is {current_date.strftime('%Y%m%d %H:%M')}")
    #current_date = datetime.datetime.now() - datetime.timedelta(days=days_back)
    #If downloading past days, set hour to 23 so entire day is downloaded (scripts only attempts download up to current hour for present day):
    if days_back>0:
        current_date = current_date.replace(hour=23)

    csv_var_mapping = {
        'air_temp': 'TA',
        'pcpn_amt_pst1hr': 'PC',}
    config_list = []
    #Grab list of stations to download data for from object store:
    #This is the updated station list for ClimateOBS
    stn_list_local = 'raw_data/ECCC_stationlist.csv'
    #ostore.get_object(local_path=stn_list_local, file_path='RFC_DATA/ECCC/metadata/ECCC_stationlist.csv')
    #stn_metadata = pd.read_csv(stn_list_local)
    stn_metadata = objstore_to_df('RFC_DATA/ECCC/metadata/ECCC_stationlist.csv')
    stn_list = stn_metadata.TC_ID
    src_stn_list = 'C' + stn_list

    #Template for file names:
    fname_template = ['{stn}/{dt_str}-{stn}-AUTO-swob.xml','{stn}/{dt_str}-{stn}-MAN-swob.xml']

    #List of variables to grab data for:
    var_names = ['air_temp','avg_air_temp_pst1hr','pcpn_amt_pst1hr']
    objfolder = 'RFC_DATA/ECCC/hourly/parquet/'
    eccc_objpath = 'RFC_DATA/ECCC/hourly/csv/'
    #try downloading from hpfx first. If this fails, then try downloading from dd.weather.gc.ca:
    eccc_url_templates = [
                'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/swob-ml/{date_str}/',
                'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/swob-ml/{date_str}/'
            ]
    for url_template in eccc_url_templates:
        try:
            LOGGER.info(f"Trying ECCC download from {url_template}:")
            ECCC = data_config(objfolder,False,stn_list,src_stn_list,url_template,fname_template,var_names,eccc_objpath,csv_var_mapping)
            ECCC.update_data(current_date)
            ECCC.write_data(current_date)
            config_list.append(ECCC)
            break
        except (RuntimeError, ValueError, requests.exceptions.RequestException) as e:
                    LOGGER.warning(f"Failed to initialize ECCC from {url_template}: {e}")


    crd_objfolder = 'RFC_DATA/CRD/parquet/'
    crd_objpath = 'RFC_DATA/CRD/csv/'
    crd_stn_list = ['fw001','fw003','fw004','fw005','fw006','fw007','fw008','fw009','hy031']
    crd_fname_template = ['{stn}/{dt_str}-bc-crd-{stn}-{stn}-AUTO-swob.xml']
    crd_var_names = ['air_temp','pcpn_amt_pst1hr']
    crd_url_templates = [
            'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/swob-ml/partners/bc-crd/{date_str}/',
            'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/swob-ml/partners/bc-crd/{date_str}/'
        ]
    for crd_url_template in crd_url_templates:
        try:
            LOGGER.info(f"Trying CRD download from {crd_url_template}:")
            CRD = data_config(crd_objfolder,False,crd_stn_list,crd_stn_list,crd_url_template,crd_fname_template,crd_var_names,crd_objpath,csv_var_mapping)
            CRD.update_data(current_date)
            CRD.write_data(current_date)
            config_list.append(CRD)
            break
        except (RuntimeError, ValueError, requests.exceptions.RequestException) as e:
                    LOGGER.warning(f"Failed to initialize CRD from {crd_url_template}: {e}")

    # station_metadata = fetch_station_metadata(
    #                     crd_url_template,
    #                     current_date.strftime('%Y%m%d'),
    #                     crd_stn_list,
    #                 )
    # CRD.station_metadata.update(station_metadata)

    token = generate_token()

    tran_objfolder = 'RFC_DATA/tran_wx/parquet/'
    tran_objpath = 'RFC_DATA/tran_wx/csv/'
    tran_fname_template = ['{stn}/{dt_str}-bc-tran-{stn}-AUTO-swob.xml']
    tran_var_names = ['air_temp','pcpn_amt_pst1hr']
    tran_url_templates = [
        'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/'
        'swob-ml/partners/bc-tran/{date_str}/',
        'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/'
        'swob-ml/partners/bc-tran/{date_str}/',
    ]
    for tran_url_template in tran_url_templates:
        try:
            TRAN = data_config(
                tran_objfolder,
                False,
                [],
                [],
                tran_url_template,
                tran_fname_template,
                tran_var_names,
                tran_objpath,
                csv_var_mapping,
            )
            TRAN.update_metadata(current_date)
            TRAN.update_data(current_date)
            TRAN.write_data(current_date)
            config_list.append(TRAN)
            break
        except (RuntimeError, ValueError, requests.exceptions.RequestException) as e:
            LOGGER.warning(f"Failed to initialize TRAN from {tran_url_template}: {e}")
    else:
        LOGGER.warning("Unable to initialize TRAN from either DataMart directory")

    bchydro_objfolder = 'RFC_DATA/BCHYDRO/parquet/'
    bchydro_objpath = 'RFC_DATA/BCHYDRO/csv/'
    bchydro_stn_list = ['alm', 'bck', 'chw', 'clo', 'cmx', 'cdw', 'cqm2', 'cru2', 'dai',
                        'dcd2', 'dbc2', 'ash', 'ygs', 'gld2', 'gol2', 'hur2', 'jht',
                        'pka', 'qin2', 'rec', 'sbd2', 'shh', 'stv', 'tns', 'uce']
    bchydro_fname_template = ['{stn}/{dt_str}-bc-hydro-{stn}-AUTO-swob.xml']
    bchydro_var_names = ['air_temp','pcpn_amt_pst1hr']
    bchydro_url_templates = [
            'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/swob-ml/partners/bc-hydro/{date_str}/',
            'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/swob-ml/partners/bc-hydro/{date_str}/'
        ]
    for bchydro_url_template in bchydro_url_templates:
        try:
            LOGGER.info(f"Trying Bchydro download from {bchydro_url_template}:")
            Bchydro = data_config(bchydro_objfolder,False,bchydro_stn_list,bchydro_stn_list,bchydro_url_template,bchydro_fname_template,bchydro_var_names,bchydro_objpath,csv_var_mapping)
            Bchydro.update_data(current_date)
            Bchydro.write_data(current_date)
            config_list.append(Bchydro)
            break
        except (RuntimeError, ValueError, requests.exceptions.RequestException) as e:
                    LOGGER.warning(f"Failed to initialize Bchydro from {bchydro_url_template}: {e}")

    # station_metadata = fetch_station_metadata(
    #                     bchydro_url_template,
    #                     current_date.strftime('%Y%m%d'),
    #                     bchydro_stn_list,
    #                 )

    fwx_url_templates = [
            'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/'
            'swob-ml/partners/bc-forestry/{date_str}/',
            'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/'
            'swob-ml/partners/bc-forestry/{date_str}/',
        ]
    fwx_objfolder = 'RFC_DATA/wildfire_wx/parquet/'
    fwx_objpath = 'RFC_DATA/wildfire_wx/csv/'
    fwx_fname_template = ['{stn}/{dt_str}-bc-wmb-{stn}-AUTO-swob.xml']
    fwx_var_names = ['air_temp','pcpn_amt_pst1hr']
    fwx_url_templates = [
                'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/'
                'swob-ml/partners/bc-forestry/{date_str}/',
                'https://dd.weather.gc.ca/{date_str}/WXO-DD/observations/'
                'swob-ml/partners/bc-forestry/{date_str}/',
            ]
    for fwx_url_template in fwx_url_templates:
        try:
            FWX = data_config(
                fwx_objfolder,
                False,
                [],
                [],
                fwx_url_template,
                fwx_fname_template,
                fwx_var_names,
                fwx_objpath,
                csv_var_mapping,
            )
            FWX.update_metadata(current_date)
            break
        except (RuntimeError, ValueError, requests.exceptions.RequestException) as e:
            LOGGER.warning(f"Failed to initialize FWX from {fwx_url_template}: {e}")
    else:
        LOGGER.warning("Unable to initialize FWX from either DataMart directory")


    for config in config_list:
        missing_date_list = config.check_for_missing_data(current_date)
        for dt in missing_date_list:
            config.update_data(dt)
            config.write_data(dt)


    #url_template = 'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/swob-ml/{date_str}/'
    #ECCC = data_config(objfolder,False,stn_list,src_stn_list,url_template,fname_template,var_names)
    #date_range = [current_date]
    date_range = pd.date_range(start = current_date - pd.Timedelta(days=1), end = current_date - pd.Timedelta(days=0), freq = 'd')

    # dates = pd.date_range(start='2026-05-01', end='2026-05-19', freq='D')
    # url_template = 'http://hpfx.collab.science.gc.ca/{date_str}/WXO-DD/observations/swob-ml/{date_str}/'
    # ECCC = data_config(objfolder,False,stn_list,src_stn_list,url_template,fname_template,var_names)
    # for current_date in dates:
    #     ECCC.post_to_db(current_date, token)
    for date in date_range:
        ECCC.post_to_db(date, "wx_raw_eccc", token)
        CRD.post_to_db(date, "wx_raw_crd", token, strip_station_prefix=False)
        TRAN.post_to_db(date, "wx_raw_tran", token, strip_station_prefix=False)
        Bchydro.post_to_db(date, "wx_raw_bchydro", token, strip_station_prefix=False)
    sys.exit(0)